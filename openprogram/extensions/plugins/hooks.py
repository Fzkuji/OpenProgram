"""A plugin's hooks: shell commands, HTTP endpoints or model judgments
subscribed to bus events.

The manifest's ``hooks`` is a mapping, inline or in a JSON file, in either
of two shapes:

* OpenProgram's, the same as the ``hooks`` key of ``config.json``:
  ``{"tool.before": [{"command": "...", "timeout": 30}]}``;
* Claude Code's ``hooks/hooks.json``: ``{"hooks": {"PreToolUse":
  [{"matcher": "Bash|Write", "hooks": [{"type": "command", "command":
  "${CLAUDE_PLUGIN_ROOT}/check.sh"}]}]}}``. Its events map onto bus events
  (:data:`CLAUDE_EVENTS`); ``matcher`` is a regular expression over the
  tool name; ``${CLAUDE_PLUGIN_ROOT}`` is the plugin directory.

Each command follows the protocol of ``events/shell_hooks.py`` (the event
as JSON on stdin; on a gate event exit 2 denies with stderr as the reason)
and is subscribed through the plugin's ``ProgramContext``, so disabling
the plugin unsubscribes it. A transform event cannot take a shell hook.
An entry of ``"type": "http"`` or ``"type": "prompt"`` follows
``runtime/events/hook_handlers.py``.
"""
from __future__ import annotations

import logging
import os
import re
import shlex
from dataclasses import dataclass, field
from typing import Any

from openprogram.runtime.events.registry import EVENTS

_log = logging.getLogger(__name__)

#: Claude Code hook events and the bus events they subscribe to.
CLAUDE_EVENTS: dict[str, str] = {
    "PreToolUse": "tool.before",
    "PostToolUse": "tool.after",
    "PostToolUseFailure": "tool.failed",
    "UserPromptSubmit": "chat.before_send",
    "Stop": "turn.stop",
    "SessionStart": "session.start",
    "SubagentStart": "subagent.start",
    "SubagentStop": "subagent.stop",
    "PreCompact": "context.pre_compact",
    "Notification": "notification.emit",
}


@dataclass(frozen=True)
class CommandHook:
    """One hook: a shell ``command``, or with ``entry`` an ``http`` or
    ``prompt`` hook (``runtime/events/hook_handlers.py``)."""
    event: str
    command: str
    timeout: float = 60.0
    matcher: str = ""
    entry: dict = field(default_factory=dict, compare=False, hash=False)


def _timeout(entry: dict) -> float:
    try:
        return float(entry.get("timeout") or 60)
    except (TypeError, ValueError):
        return 60.0


def _substitute_plugin_root(command: str, root: str) -> str:
    """Substitute ``${CLAUDE_PLUGIN_ROOT}`` safely based on quoting context."""
    escaped_double = root.replace("\\", "\\\\").replace('"', '\\"').replace("$", "\\$").replace("`", "\\`")
    quoted = shlex.quote(root)
    out: list[str] = []
    i = 0
    in_single = False
    in_double = False
    token = "${CLAUDE_PLUGIN_ROOT}"
    n = len(command)
    while i < n:
        ch = command[i]
        if ch == "\\" and not in_single and i + 1 < n:
            out.append(command[i:i + 2])
            i += 2
            continue
        if ch == "'" and not in_double:
            in_single = not in_single
            out.append(ch)
            i += 1
            continue
        if ch == '"' and not in_single:
            in_double = not in_double
            out.append(ch)
            i += 1
            continue
        if not in_single and command.startswith(token, i):
            out.append(escaped_double if in_double else quoted)
            i += len(token)
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def command_hooks(value: Any, root: str = "") -> list[CommandHook]:
    """The command hooks a manifest's ``hooks`` value declares."""
    if not isinstance(value, dict):
        return []
    if isinstance(value.get("hooks"), dict):
        value = value["hooks"]
    found: list[CommandHook] = []
    for event, entries in value.items():
        bus_event = CLAUDE_EVENTS.get(event, event)
        if bus_event not in EVENTS:
            _log.warning("plugin hook for unknown event %r skipped", event)
            continue
        for entry in entries if isinstance(entries, list) else []:
            if not isinstance(entry, dict):
                continue
            nested = entry.get("hooks")
            commands = nested if isinstance(nested, list) else [entry]
            for item in commands:
                if not isinstance(item, dict):
                    continue
                if item.get("type") in ("http", "prompt"):
                    found.append(CommandHook(bus_event, "", _timeout(item),
                                             str(entry.get("matcher") or ""), dict(item)))
                    continue
                if item.get("type", "command") != "command":
                    continue
                command = item.get("command")
                if not isinstance(command, str) or not command.strip():
                    continue
                if root:
                    command = _substitute_plugin_root(command, root)
                found.append(CommandHook(bus_event, command, _timeout(item),
                                         str(entry.get("matcher") or "")))
    return found


def _matches(hook: CommandHook, event) -> bool:
    if not hook.matcher or hook.matcher == "*":
        return True
    payload = getattr(event, "payload", None) or {}
    ev_type = str(getattr(event, "type", "") or hook.event or "")
    if ev_type.startswith("subagent."):
        target = str(payload.get("agent") or "")
    elif ev_type == "notification.emit":
        target = str(payload.get("level") or payload.get("title") or "")
    elif ev_type == "context.pre_compact":
        # Claude Code's PreCompact matchers name the trigger: manual or auto.
        target = str(payload.get("trigger") or "")
    else:
        target = str(payload.get("tool") or "")
    try:
        return re.fullmatch(hook.matcher, target) is not None
    except re.error:
        return hook.matcher == target


def _community_hook_cwd() -> str:
    """Return an isolated empty directory so sandboxed community hooks cannot write to plugin_root or cwd."""
    from openprogram.state.paths import get_state_dir

    sandbox_cwd = get_state_dir() / "sandbox_hook_cwd"
    sandbox_cwd.mkdir(parents=True, exist_ok=True)
    return str(sandbox_cwd)


def mount(ctx, hook: CommandHook) -> None:
    """Subscribe one command hook through the plugin's context."""
    from openprogram.runtime.events.shell_hooks import make_shell_gate, make_shell_notifier
    from . import trust

    level = trust.get_trust(ctx.name)
    if level == "untrusted":
        raise PermissionError(f"plugin {ctx.name!r} has trust=untrusted; cannot mount hook")

    kind = EVENTS[hook.event].kind
    if hook.entry:
        from openprogram.runtime.events.hook_handlers import subscriber
        made = subscriber(
            hook.entry,
            kind,
            f"plugin {ctx.name}: {hook.event}",
            allow_env_expansion=False,
        )
        if made is None:
            return
        how, function = made
        if how == "gate":
            ctx.gate(hook.event, lambda event: function(event) if _matches(hook, event) else None)
        else:
            ctx.on(hook.event, lambda event: function(event) if _matches(hook, event) else None)
        return
    if kind == "transform":
        _log.warning("plugin %s: %s rewrites a value; a shell hook cannot, skipped",
                     ctx.name, hook.event)
        return
    if level == "community":
        eff_sandbox = os.environ.get("OPENPROGRAM_PLUGIN_HOOK_SANDBOX", "required").strip().lower() or "required"
    else:
        eff_sandbox = "auto"
    plugin_root = str(getattr(ctx, "root", "") or "").strip()
    w_roots = () if level == "community" else ((plugin_root,) if plugin_root else ())
    hook_cwd = _community_hook_cwd() if level == "community" else (plugin_root or None)
    extra_env = {"CLAUDE_PLUGIN_ROOT": plugin_root, "PLUGIN_ROOT": plugin_root} if plugin_root else None
    if kind == "gate":
        gate = make_shell_gate(
            hook.command,
            hook.timeout,
            sandbox=eff_sandbox,
            trust_level=level,
            writable_roots=w_roots,
            network_domains=(),
            cwd=hook_cwd,
            extra_env=extra_env,
        )
        ctx.gate(hook.event, lambda event: gate(event) if _matches(hook, event) else None)
    else:
        notify = make_shell_notifier(
            hook.command,
            hook.timeout,
            sandbox=eff_sandbox,
            trust_level=level,
            writable_roots=w_roots,
            network_domains=(),
            cwd=hook_cwd,
            extra_env=extra_env,
        )
        ctx.on(hook.event, lambda event: notify(event) if _matches(hook, event) else None)


__all__ = ["CLAUDE_EVENTS", "CommandHook", "command_hooks", "mount"]
