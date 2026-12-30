"""An outside agent's tool calls, decided as OpenProgram's own.

An agent has names of its own for its tools and their arguments. They are
translated here (:func:`known_calls`), and ``policy.permission_decision``
decides, under the agent's name and under OpenProgram's. Three things only
this side knows: what the agent asks is answered here only in Auto and Bypass
(:func:`live_verdict`), a command or file the agent did not send is asked
about when a scoped deny or ask rule needs it or in Accept edits, and Plan
refuses every call that does not read, also of a tool OpenProgram has no
name for.
"""
from __future__ import annotations

import copy
import json
import os
import shlex
from collections.abc import Mapping
from dataclasses import replace
from types import SimpleNamespace
from typing import Any, Optional

from openprogram.runtime import program_host
from openprogram.runtime.permissions import file_safety, policy, refusal
from openprogram.runtime.permissions.auto_mode.classifier import safe_call
from openprogram.runtime.permissions.modes import global_default_permission, resolve_mode
from openprogram.runtime.permissions.refusal import Decision
from openprogram.runtime.permissions.rule import parse_rule
from openprogram.runtime.permissions.tool_profiles import NamedCall

_READ_KINDS = frozenset({"read", "search", "fetch", "think"})
_MUTATING_KINDS = frozenset({"execute", "edit", "write", "delete", "move"})

_TOOL_NAME_MAP: dict[str, str] = {
    "bash": "bash",
    "sh": "bash",
    "zsh": "bash",
    "shell": "bash",
    "shell_command": "bash",
    "exec_command": "bash",
    "local_shell": "bash",
    "terminal": "bash",
    "command": "bash",
    "run_command": "bash",
    "run_shell_command": "bash",
    "run_terminal_cmd": "bash",
    "run_terminal_command": "bash",
    "shelltoolcall": "bash",
    "execute": "bash",
    "exec": "bash",
    "powershell": "bash",
    "pwsh": "bash",
    "cmd": "bash",
    "edit": "edit",
    "edit_file": "edit",
    "edit_file_content": "edit",
    "edittoolcall": "edit",
    "multiedit": "edit",
    "str_replace_editor": "edit",
    "replace_file_content": "edit",
    "multi_replace_file_content": "edit",
    "patch": "edit",
    "apply_patch": "apply_patch",
    "write": "write",
    "write_file": "write",
    "write_to_file": "write",
    "writetoolcall": "write",
    "create_file": "write",
    "read": "read",
    "read_file": "read",
    "readtoolcall": "read",
    "view_file": "read",
    "view_file_outline": "read",
    "view_code_item": "read",
    "glob": "read",
    "grep": "read",
    "ripgrep": "read",
    "ls": "read",
    "list_dir": "read",
    "list_directory": "read",
    "list_files": "read",
    "search": "read",
    "find_by_name": "read",
    "grep_search": "read",
    "fetch": "web_fetch",
    "webfetch": "web_fetch",
    "web_fetch": "web_fetch",
    "read_url_content": "web_fetch",
}

#: The names agents give the argument that is a shell call's command line.
_COMMAND_KEYS = ("command", "cmd", "command_line", "commandLine", "CommandLine", "shell_command", "script")
_PATH_KEYS = ("path", "file_path", "filePath", "target_file", "targetFile", "TargetFile", "file", "notebook_path")
_FOLDER_KEYS = ("workdir", "cwd", "directory", "dir_path")


def _known_name(tool: str, kind: str = "") -> str:
    """OpenProgram's name for an agent's tool, by the kind and the name the agent gives it."""
    raw = str(tool or "").strip()
    low, kind_low = raw.lower(), str(kind or "").strip().lower()
    if kind_low == "execute":
        # The title of such a call can be the command itself, such as ``ls``.
        return "bash"
    if low in _TOOL_NAME_MAP:
        return _TOOL_NAME_MAP[low]
    if kind_low in ("edit", "write", "move"):
        return "write" if kind_low == "write" else "edit"
    if kind_low == "fetch":
        return "web_fetch"
    if kind_low in _READ_KINDS:
        return "read"
    if kind_low == "delete":
        return "delete"
    return raw if raw and program_host.host().get(raw) is not None else low or kind_low or "tool"


def names_a_tool(name: str) -> bool:
    """Whether ``name`` is the usual name of a tool, and not a text an agent wrote about one call."""
    return str(name or "").strip().lower() in _TOOL_NAME_MAP


def _with_command(args: dict[str, Any]) -> dict[str, Any]:
    """A shell call's arguments with its command line as ``command`` and its folder as ``workdir``, as ``bash``
    has them. An agent may name them otherwise, or send a program and a list of its arguments."""
    folder = next((args[key] for key in _FOLDER_KEYS if isinstance(args.get(key), str) and args[key]), None)
    if folder:
        args = {**args, "workdir": folder}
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


def _needed_by_rules(rules: Any, names: tuple[str, ...]) -> bool:
    """Whether a deny or ask rule for one of these tools depends on what the call is about."""
    parsed = [parse_rule(raw) for raw in (*(getattr(rules, "deny", None) or ()), *(getattr(rules, "ask", None) or ()))]
    return any(rule.pattern is not None and any(policy._tool_name_matches(rule.tool_name, name) for name in names)
               for rule in parsed)


def command_shell_of(tool: str, kind: str = "") -> str | None:
    """The shell an outside agent's command runs in, or None for the host shell.

    A tool named after its shell does not run where OpenProgram's own commands
    do, which may be another one. A tool that names no shell (``run_command``, a
    call of ACP kind ``execute``) is ``"windows"`` on Windows, where the
    agent may use any: Gemini CLI, for one, runs its commands in PowerShell.
    """
    raw = str(tool or "").strip().lower()
    if raw in ("powershell", "pwsh"):
        return "powershell"
    if raw == "cmd":
        return "cmd"
    if os.name != "nt" or _known_name(tool, kind) != "bash":
        return None
    if raw in ("bash", "sh", "zsh"):
        return "posix"
    return "windows"


def is_read_only_acp_call(tool: str, kind: str = "") -> bool:
    """Return True when an ACP tool call only reads/searches/thinks."""
    kind_low = str(kind or "").strip().lower()
    if kind_low in _MUTATING_KINDS:
        return False
    return kind_low in _READ_KINDS or _known_name(tool, kind) == "read"


def known_calls(tool: str, arguments: dict[str, Any] | None = None, kind: str = "") -> list[NamedCall]:
    """The OpenProgram calls an agent's call is: one, or one for each file it names."""
    args = arguments if isinstance(arguments, dict) else {}
    name = _known_name(tool, kind)
    patch = next((args[key] for key in ("patch", "input") if str(args.get(key) or "").lstrip().startswith("*** Begin Patch")), None)
    forms = [args]
    if name in ("edit", "apply_patch") and patch is not None:
        name, forms = "apply_patch", [{"patch": patch}]
    elif name == "bash":
        forms = [_with_command(args)]
    elif name in ("read", "edit", "write"):
        listed = args["paths"] if isinstance(args.get("paths"), list) else []
        files = dict.fromkeys(path for path in (*listed, *map(args.get, _PATH_KEYS)) if isinstance(path, str) and path.strip())
        forms = [{**args, "path": path, "file_path": path} for path in files] or forms
    return [NamedCall(_tool(name), form, shell=command_shell_of(tool, kind)) for form in forms]


def known_call(tool: str, arguments: dict[str, Any] | None = None, kind: str = "") -> tuple[str, dict[str, Any]]:
    """An agent's call by OpenProgram's name for it, whose danger its card shows."""
    call = known_calls(tool, arguments, kind)[0]
    return call.tool.name, call.arguments


def _tool(name: str) -> Any:
    return program_host.host().get(name) or SimpleNamespace(name=name)


def effective_mode(req: Any) -> str:
    """The canonical permission mode of ``req``, else ``global_default_permission()``."""
    return resolve_mode(getattr(req, "permission_mode", None))


def _mode(req: Any) -> str:
    return effective_mode(req)


# --- external harness permission-mode mappers ------------------------------

_CLAUDE_MODES = {
    "default": "ask",
    "plan": "plan",
    "auto": "auto",
    "bypasspermissions": "bypass",
}

_CODEX_SANDBOX_ALIASES = {
    "danger-full-access": "danger-full-access",
    "dangerfullaccess": "danger-full-access",
    "disabled": "danger-full-access",
    "workspace-write": "workspace-write",
    "workspacewrite": "workspace-write",
    "read-only": "read-only",
    "readonly": "read-only",
}

_CODEX_AUTO_REVIEWERS = frozenset({"auto_review", "guardian_subagent"})

_ANTIGRAVITY_MODES = {
    "turbo": "bypass",
    "auto": "auto",
    "default": "auto",
    "request_review": "ask",
}


def claude_permission_mode(raw: Any, *, allow_accept_edits: bool = False) -> Optional[str]:
    """Map Claude Code's ``permissions.defaultMode`` to OpenProgram's canonical mode, or None."""
    if not isinstance(raw, str):
        return None
    token = raw.strip().lower()
    if token == "acceptedits":
        return "acceptEdits" if allow_accept_edits else None
    return _CLAUDE_MODES.get(token)


def _codex_sandbox_token(raw: Any) -> str:
    """Normalize a Codex ``sandbox_mode`` string or ``sandbox_policy`` JSON/dict."""
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return ""
        if text.startswith("{"):
            try:
                raw = json.loads(text)
            except ValueError:
                return ""
        else:
            return _CODEX_SANDBOX_ALIASES.get(text.lower(), "")
    if not isinstance(raw, Mapping):
        return ""
    kind = str(raw.get("type") or "").strip().lower()
    if kind in _CODEX_SANDBOX_ALIASES:
        return _CODEX_SANDBOX_ALIASES[kind]
    if kind == "managed":
        fs = raw.get("file_system")
        if isinstance(fs, Mapping):
            entries = fs.get("entries")
            if isinstance(entries, list) and entries:
                has_path_write = any(
                    isinstance(entry, Mapping)
                    and str(entry.get("access") or "").lower() == "write"
                    and isinstance(entry.get("path"), Mapping)
                    and str(entry["path"].get("type") or "").lower() == "path"
                    for entry in entries
                )
                if has_path_write:
                    return "workspace-write"
                if str(fs.get("type") or "").lower() == "restricted":
                    return "read-only"
    return ""


def codex_thread_permission_mode(
    approval_policy: Any,
    sandbox_policy: Any,
    approvals_reviewer: Any = None,
    *,
    allow_accept_edits: bool = False,
) -> Optional[str]:
    """Map Codex's ``(approval_policy, sandbox_mode/sandbox_policy, approvals_reviewer)``
    to OpenProgram's canonical mode without silently weakening permissions."""
    approval = approval_policy.strip().lower() if isinstance(approval_policy, str) else ""
    sandbox = _codex_sandbox_token(sandbox_policy)
    reviewer = approvals_reviewer.strip().lower() if isinstance(approvals_reviewer, str) else ""
    if not approval and not sandbox:
        return None
    if approval == "never":
        if sandbox == "danger-full-access":
            return "bypass"
        if sandbox == "workspace-write":
            return "auto"
        if sandbox == "read-only":
            return "plan"
        return None
    if approval == "untrusted":
        return "ask"
    if approval in ("on-request", "on-failure"):
        if sandbox == "read-only":
            return "ask"
        if sandbox == "danger-full-access":
            return "ask"
        if reviewer in _CODEX_AUTO_REVIEWERS:
            return "auto"
        if sandbox == "workspace-write" and allow_accept_edits:
            return "acceptEdits"
        return "ask"
    if not approval and sandbox == "read-only":
        return "ask"
    return None


def codex_effective_permission_fields(config: Mapping[str, Any]) -> tuple[Any, Any, Any]:
    """Return ``(approval_policy, sandbox_mode, approvals_reviewer)`` from a parsed Codex
    ``config.toml``, respecting an active ``[profiles.<name>]`` table when set."""
    if not isinstance(config, Mapping):
        return None, None, None
    profile_name = config.get("profile")
    profiles = config.get("profiles")
    active = (
        profiles.get(profile_name)
        if isinstance(profile_name, str) and profile_name and isinstance(profiles, Mapping)
        else None
    )
    active_map = active if isinstance(active, Mapping) else {}
    return (
        active_map.get("approval_policy", config.get("approval_policy")),
        active_map.get("sandbox_mode", config.get("sandbox_mode")),
        active_map.get("approvals_reviewer", config.get("approvals_reviewer")),
    )


def codex_permission_mode(config: Mapping[str, Any], *, allow_accept_edits: bool = False) -> Optional[str]:
    """Map a parsed Codex ``config.toml`` table to OpenProgram's canonical mode, or None."""
    approval, sandbox, reviewer = codex_effective_permission_fields(config)
    return codex_thread_permission_mode(approval, sandbox, reviewer, allow_accept_edits=allow_accept_edits)


def antigravity_permission_mode(raw: Any) -> Optional[str]:
    """Map an Antigravity ``permissionPreset`` / ``globalPreset`` value to OpenProgram's mode."""
    from openprogram.runtime.harnesses.antigravity.client import normalize_permission_preset

    token = normalize_permission_preset(raw if isinstance(raw, str) else None)
    return _ANTIGRAVITY_MODES.get(token or "")


def hermes_permission_mode(config: Mapping[str, Any]) -> Optional[str]:
    """Map Hermes Agent's ``approvals.mode`` (``off`` / ``smart`` / ``manual``) to OpenProgram's mode."""
    if not isinstance(config, Mapping):
        return None
    approvals = config.get("approvals")
    if not isinstance(approvals, Mapping) or "mode" not in approvals:
        return None
    raw = approvals.get("mode")
    # PyYAML 1.1 parses unquoted ``mode: off`` as bool False.
    if raw is False:
        return "bypass"
    if not isinstance(raw, str):
        return None
    return {"off": "bypass", "smart": "auto", "manual": "ask"}.get(raw.strip().lower())


#: The outcomes of a decision, the strictest first.
_STRICTEST = ("deny", "ask", "auto", "allow")

#: Modes in which an agent that asks anyway (its own mode did not take, or the
#: mode was changed while it ran) is answered here instead of by the person,
#: and in which unsent command or path arguments do not trigger ``NOT_SENT``
#: unless a scoped deny or ask rule requires them.
_ANSWERED_HERE = frozenset({"auto", "bypass"})


def evaluate_harness_permission(
    req: Any,
    *,
    tool: str,
    arguments: dict[str, Any] | None = None,
    kind: str = "",
) -> Decision:
    """The decision on an outside agent's call: ``allow``, ``deny`` or ``ask``.

    It is that of the same call of OpenProgram's own agent. A call that names several files is
    decided for each, and the strictest holds.
    """
    req = copy.copy(req)
    req.permission_mode = mode = _mode(req)
    tool = str(tool or "") or "tool"
    calls = known_calls(tool, arguments, kind)
    decided = [
        policy.permission_decision(call.tool, req, call.arguments) if call.tool.name == tool
        else policy.permission_decision(_tool(tool), req, call.arguments, runs=call) for call in calls]
    decision, call = min(zip(decided, calls), key=lambda pair: _STRICTEST.index(pair[0].outcome))
    if decision.outcome == "deny":
        return decision
    name = call.tool.name
    args = call.arguments if len(calls) == 1 else dict(arguments or {})
    changes = str(kind or "").strip().lower() in _MUTATING_KINDS
    if mode == "plan" and not is_read_only_acp_call(tool, kind) and (changes or not safe_call(name, args, call.shell)):
        return policy._deny(refusal.plan(tool, args))
    if name == "bash":
        unsent, judged = not args.get("command"), (tool, "bash")
    else:
        unsent = file_safety.names_written_files(name) and not file_safety.written_targets(name, call.arguments)
        judged = (tool, name, "edit", "write")
    if unsent and decision.outcome != "ask" and (
            decision.layer == "mode" and mode not in _ANSWERED_HERE
            or _needed_by_rules(getattr(req, "permission_rules", None), judged)):
        # A scoped rule, or the written-file check in Accept edits, needs the missing command or path.
        return policy._ask_or_nobody(call.tool, req, args, "NOT_SENT", "mode")
    if decision.outcome != "auto":
        return decision
    if _reviewed_safe(name, args, getattr(req, "session_id", None)):
        return policy._allow("mode", "AUTO_CLASSIFIER_ALLOW")
    return policy._ask_or_nobody(call.tool, req, args, "AUTO_REVIEW", "mode")


def _reviewed_safe(norm: str, args: dict[str, Any], session_id: Any) -> bool:
    """Whether the Auto review passes a call. It runs on a thread of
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


#: How long a call waits for its review before the person is asked.
_REVIEW_SECONDS = 40.0


def current_request(req: Any) -> Any:
    """``req`` with the permission mode and rules chosen now: a mode changed
    while the turn runs decides the agent's next request."""
    try:
        from openprogram.runtime.permissions.approvals.lifecycle import current_permission_request
        return current_permission_request(req)
    except Exception:  # noqa: BLE001 - the turn's own mode still decides
        return req


def live_verdict(req: Any, *, tool: str, arguments: dict[str, Any] | None = None, kind: str = "") -> Decision:
    """What to answer an agent that has its own permission modes (Claude Code,
    Codex) when it asks: ``allow`` or ``deny`` without a card, or ``ask``.

    Such an agent decides by itself what to ask about, so what a mode other
    than Auto and Bypass says of the call is left to the person, where there
    is one to ask. In Auto and Bypass the mode chosen here decides: the agent
    asks when its own mode did not take (Claude Code without its auto mode
    asks about every call) or was changed mid-turn.
    """
    current = current_request(req)
    decision = evaluate_harness_permission(current, tool=tool, arguments=arguments, kind=kind)
    if decision.layer != "mode" or _mode(current) in _ANSWERED_HERE or not policy.can_approve(current):
        return decision
    return replace(decision, outcome="ask", refusal=None)


def allowed_now(req: Any, *, tool: str, arguments: dict[str, Any] | None = None,
                kind: str = ""):
    """For a card that is waiting: whether a mode chosen since allows the call
    (Bypass, or a rule). Auto is not asked again: it already sent the card."""
    def check() -> bool:
        current = current_request(req)
        decision = evaluate_harness_permission(
            current, tool=tool, arguments=arguments, kind=kind)
        return decision.outcome == "allow" and (_mode(current) == "bypass" or decision.layer == "rule")
    return check


def has_deny_rules(req: Any) -> bool:
    """Return True when ``req`` carries explicit deny permission rules."""
    rules = getattr(req, "permission_rules", None)
    return bool(getattr(rules, "deny", None))


def plan_mode_prefix(req: Any) -> str:
    """Return the read-only instruction prefix when ``req.permission_mode == 'plan'``."""
    if _mode(req) == "plan":
        return (
            "[Plan mode: read-only. Inspect and plan only; "
            "do not edit files, create/delete files, or run mutating commands.]"
        )
    return ""


__all__ = [
    "allowed_now",
    "antigravity_permission_mode",
    "claude_permission_mode",
    "codex_effective_permission_fields",
    "codex_permission_mode",
    "codex_thread_permission_mode",
    "command_shell_of",
    "current_request",
    "effective_mode",
    "evaluate_harness_permission",
    "hermes_permission_mode",
    "known_call",
    "known_calls",
    "live_verdict",
    "names_a_tool",
    "has_deny_rules",
    "is_read_only_acp_call",
    "plan_mode_prefix",
]
