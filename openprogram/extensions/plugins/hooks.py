"""A plugin's hooks: shell commands, HTTP endpoints or model judgments
subscribed to bus events.

The manifest's ``hooks`` is a mapping, inline or in a JSON file, in either
of two shapes:

* OpenProgram's, the same as the ``hooks`` key of ``config.json``:
  ``{"tool.before": [{"command": "...", "timeout": 30}]}``;
* Claude Code's ``hooks/hooks.json``: ``{"hooks": {"PreToolUse":
  [{"matcher": "Bash|Write", "hooks": [{"type": "command", "command":
  "${CLAUDE_PLUGIN_ROOT}/check.sh"}]}]}}``. Its events map onto bus events
  (:data:`CLAUDE_EVENTS`); ``matcher`` names tools as Claude Code does or as
  OpenProgram does (``runtime/events/claude_hooks.py``);
  ``${CLAUDE_PLUGIN_ROOT}`` is the plugin directory and
  ``${CLAUDE_PLUGIN_DATA}`` the folder it keeps across updates.

Each command follows the protocol of ``events/shell_hooks.py`` (the event
as JSON on stdin; on a gate event exit 2 denies with stderr as the reason)
and is subscribed through the plugin's ``ProgramContext``, so disabling
the plugin unsubscribes it. A transform event cannot take a shell hook.
An entry of ``"type": "http"`` or ``"type": "prompt"`` follows
``runtime/events/hook_handlers.py``. ``"shell"`` and ``"args"`` mean what
they mean in ``config.json``, in either shape.

The command of a ``community`` plugin runs only inside the OS sandbox. On
Windows that needs WSL2, which most computers do not have: there the hook is
not mounted, and the plugin says so when it is enabled. The command of a
``verified`` plugin runs in the sandbox where there is one and otherwise in
the host shell, in both cases with an environment without credentials.

The sandbox of Windows is bash inside WSL2 and has no Windows PowerShell. For
a hook with ``"shell": "powershell"`` there is therefore no sandbox there: it
runs in the host's PowerShell for a ``verified`` plugin and is not mounted for
a ``community`` one.
"""
from __future__ import annotations

import inspect
import logging
import os
import re
import shlex
import sys
from dataclasses import dataclass, field, replace
from typing import Any

from openprogram.runtime.events.claude_hooks import CLAUDE_EVENTS, condition_holds, matches
from openprogram.runtime.events.registry import EVENTS

_log = logging.getLogger(__name__)


@dataclass(frozen=True)
class CommandHook:
    """One hook: a shell ``command``, or with ``entry`` an ``http`` or
    ``prompt`` hook (``runtime/events/hook_handlers.py``)."""
    event: str
    command: str
    timeout: float = 60.0
    matcher: str = ""
    # A permission rule the call has to be one of, as ``if`` in the manifest.
    condition: str = ""
    entry: dict = field(default_factory=dict, compare=False, hash=False)
    shell: str = "bash"
    args: tuple[str, ...] | None = None
    # ``command`` with the plugin's folders in PowerShell syntax, for a bash
    # hook on a Windows host without bash.
    powershell_command: str = field(default="", compare=False)
    # ``command`` and ``args`` of a bash or args hook as the manifest writes them.
    written: tuple[str, tuple[str, ...] | None] | None = field(default=None, compare=False)
    fail_closed: bool = False
    run_async: bool = False
    priority: int = 100

    def placed(self, root: str, data: str = "") -> tuple[str, list[str] | None]:
        """``command`` and ``args`` for a machine on which the plugin directory
        is ``root`` and the folder it keeps across updates ``data``."""
        command, args = self.written or (self.command, self.args)
        folders = _folders(root, data)
        if args is None:
            return _substitute_folders(command, folders), None
        # No shell reads these, so a folder needs no quoting.
        return _with_folders(command, folders), [_with_folders(arg, folders) for arg in args]


def _timeout(entry: dict) -> float:
    try:
        return float(entry.get("timeout") or 60)
    except (TypeError, ValueError):
        return 60.0


def _priority(item: dict, outer: dict | None = None) -> int:
    raw = item.get("priority")
    if raw is None and outer is not None:
        raw = outer.get("priority")
    if raw is None:
        return 100
    try:
        return int(raw)
    except (TypeError, ValueError):
        return 100


def _flag(item: dict, outer: dict, key: str) -> bool:
    if key in item:
        return item.get(key) is True
    return outer.get(key) is True


def _folders(root: str, data: str) -> dict[str, str]:
    """The variables of a plugin's folders and what they stand for; a folder that is not known is left out."""
    return {token: folder for token, folder in (("${CLAUDE_PLUGIN_ROOT}", root), ("${CLAUDE_PLUGIN_DATA}", data)) if folder}


def _with_folders(text: str, folders: dict[str, str]) -> str:
    for token, folder in folders.items():
        text = text.replace(token, folder)
    return text


# What comes before a word that a shell parses as source once more: the argument
# of ``bash -c`` and of ``eval`` or ``trap``.
_SHELL_SOURCE_NEXT = re.compile(
    r"""(?:(?:^|[\s;&|(/\\"'])(?:ba|da|z|k|a)?sh(?:\.exe)?["']?
        (?:\s+(?:[-+][oO]\s+\w+|--(?:rcfile|init-file)\s+\S+|[-+][\w-]+))*?
        \s+-[a-zA-Z]*c[a-zA-Z]*
      |(?:^|[\n;&|({]|\b(?:then|do|else)\s)\s*(?:eval|trap))
    \s+$""", re.VERBOSE)


def _substitute_folders(command: str, folders: dict[str, str]) -> str:
    """Substitute the plugin's folders in bash source safely based on quoting context."""
    def in_double_quotes(path: str) -> str:
        return path.replace("\\", "\\\\").replace('"', '\\"').replace("$", "\\$").replace("`", "\\`")

    out: list[str] = []
    i = 0
    in_single = False
    in_double = False
    word = 0  # Where the current word starts.
    n = len(command)
    while i < n:
        ch = command[i]
        if ch in " \t\r\n;&|()" and not in_single and not in_double:
            word = i + 1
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
        token = next((name for name in folders if command.startswith(name, i)), None)
        if token is not None:
            folder = folders[token]
            # A program that gets the string may read the path as source, where a
            # backslash is an escape; Windows accepts slashes.
            slashed = folder.replace("\\", "/") if sys.platform == "win32" else folder
            source = (in_single or in_double) and _SHELL_SOURCE_NEXT.search(
                re.sub(r"\\\r?\n", " ", command[:word]))
            if source and in_single:
                # The second shell expands the exported variable, whatever characters the path has.
                out.append(token)
            elif in_single:
                # A quoted string cannot hold its own quote: it ends, and another one holds the quote.
                out.append(slashed.replace("'", "'\"'\"'"))
            elif in_double:
                out.append(in_double_quotes(slashed if source else folder))
            else:
                out.append(shlex.quote(folder))
            i += len(token)
            continue
        out.append(ch)
        i += 1
    return "".join(out)


# The parts of PowerShell source that expand no variable (here-strings and
# strings in single quotes; PowerShell reads the typographic quotes as quotes
# too), the parts that are kept as they are, and the plugin's folders.
_POWERSHELL_PARTS = re.compile(
    r"""(?P<literal>@['\u2018-\u201b][ \t]*\r?\n.*?\n['\u2018-\u201b]@)
    |(?P<single>['\u2018-\u201b](?:[^'\u2018-\u201b]|['\u2018-\u201b]{2})*['\u2018-\u201b])
    |@["\u201c-\u201e][ \t]*\r?\n.*?\n["\u201c-\u201e]@
    |["\u201c-\u201e](?:[^`"\u201c-\u201e]|`.|["\u201c-\u201e]{2})*["\u201c-\u201e]
    |`. |<\#.*?\#> |(?<![^\s;|&(){}])\#[^\n]*
    |\$\{(?P<folder>CLAUDE_PLUGIN_(?:ROOT|DATA))\}""",
    re.DOTALL | re.VERBOSE)
_POWERSHELL_STATEMENT_START = re.compile(r"(?:^|(?<!`)(?<!`\r)[\n;|{(]|&&)\s*$")


def _powershell_folders(command: str, folders: dict[str, str], *, call: bool) -> str:
    """Substitute the plugin's folders in PowerShell source.

    Each becomes PowerShell's spelling of the environment variable the hook
    gets, and the folder itself in a string that expands no variable. A
    path that starts a statement is an expression to PowerShell; with
    ``call`` it is called as the program it names, as bash does.
    """
    from openprogram.host._platform.command_shell import powershell_quoted

    variables = {token: token.replace("${", "${env:") for token in folders}

    def substituted(part: re.Match) -> str:
        text = part.group()
        if part["literal"]:
            return _with_folders(text, folders)
        if part["single"]:
            return _with_folders(text, {token: powershell_quoted(folder)[1:-1] for token, folder in folders.items()})
        if part["folder"]:
            variable = variables.get(text, text)
            starts = (call and command[part.end():part.end() + 1] in ("/", "\\")
                      and _POWERSHELL_STATEMENT_START.search(command[:part.start()]))
            return f"& {variable}" if starts else variable
        if text.startswith(("`", "#", "<#")):
            return text
        return _with_folders(text, variables)

    return _POWERSHELL_PARTS.sub(substituted, command)


def command_hooks(value: Any, root: str = "", data: str = "") -> list[CommandHook]:
    """The command hooks a manifest's ``hooks`` value declares. ``root`` is the
    plugin directory and ``data`` the folder it keeps across updates."""
    from openprogram.runtime.events.shell_hooks import entry_shell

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
            if not isinstance(entry, dict) or entry.get("enabled") is False:
                continue
            nested = entry.get("hooks")
            commands = nested if isinstance(nested, list) else [entry]
            for item in commands:
                if not isinstance(item, dict) or item.get("enabled") is False:
                    continue
                fail_closed = _flag(item, entry, "fail_closed")
                run_async = _flag(item, entry, "async")
                priority = _priority(item, entry)
                if item.get("type") in ("http", "prompt", "agent"):
                    item_entry = dict(item)
                    if fail_closed:
                        item_entry["fail_closed"] = True
                    found.append(CommandHook(
                        bus_event, "", _timeout(item), str(entry.get("matcher") or ""),
                        condition=str(item.get("if") or ""), entry=item_entry,
                        fail_closed=fail_closed, run_async=run_async, priority=priority,
                    ))
                    continue
                if item.get("type", "command") != "command":
                    continue
                command = item.get("command")
                if not isinstance(command, str) or not command.strip():
                    continue
                runs_in = entry_shell(item, f"plugin hook: {event}")
                if runs_in is None:
                    continue
                shell, args = runs_in
                in_powershell = ""
                hook = CommandHook(bus_event, command, written=(command, None if args is None else tuple(args)))
                if root and args is not None:
                    command, args = hook.placed(root, data)
                elif root and shell == "powershell":
                    command = _powershell_folders(command, _folders(root, data), call=True)
                elif root:
                    # A path that starts a statement names a shell script here,
                    # which Windows would open in an application instead.
                    in_powershell = _powershell_folders(command, _folders(root, data), call=False)
                    command, _ = hook.placed(root, data)
                found.append(replace(
                    hook, command=command, timeout=_timeout(item),
                    matcher=str(entry.get("matcher") or ""),
                    condition=str(item.get("if") or ""), shell=shell,
                    args=None if args is None else tuple(args),
                    powershell_command=in_powershell,
                    fail_closed=fail_closed, run_async=run_async, priority=priority,
                ))
    return found


def _matches(hook: CommandHook, event) -> bool:
    return matches(hook.matcher, event) and condition_holds(hook.condition, event)


def _community_hook_cwd() -> str:
    """Return an isolated empty directory so sandboxed community hooks cannot write to plugin_root or cwd."""
    from openprogram.state.paths import get_state_dir

    sandbox_cwd = get_state_dir() / "sandbox_hook_cwd"
    sandbox_cwd.mkdir(parents=True, exist_ok=True)
    return str(sandbox_cwd)


def _sandbox_missing(hook: CommandHook) -> str:
    """Why this computer cannot run ``hook`` in the OS sandbox it requires, or ``""``.

    Where the owner's ``sandbox.unavailable_policy`` is ``refuse``, the hook
    is mounted all the same and refuses what it cannot check.
    """
    from openprogram.host import sandbox
    from openprogram.runtime.events.shell_hooks import sandbox_shell_reason

    if sys.platform != "win32" or (sandbox.unavailable_policy() == sandbox.UNAVAILABLE_POLICY_REFUSE
                                   and not sandbox.refuses_by_default()):
        return ""
    return sandbox.unavailable_reason() or sandbox_shell_reason(hook.shell, hook.args)


def _register_gate(ctx, event_type: str, handler, *, fail_closed: bool, priority: int) -> None:
    kwargs: dict[str, Any] = {}
    try:
        params = inspect.signature(ctx.gate).parameters
    except (TypeError, ValueError):
        params = {}
    if "fail_closed" in params:
        kwargs["fail_closed"] = fail_closed
    if "priority" in params:
        kwargs["priority"] = priority
    ctx.gate(event_type, handler, **kwargs)


def mount(ctx, hook: CommandHook) -> str:
    """Subscribe one command hook through the plugin's context.

    Returns why the hook is not mounted, for the owner to read; ``""`` for a
    mounted one.
    """
    from openprogram.runtime.events.shell_hooks import make_shell_gate, make_shell_notifier
    from . import paths, trust

    level = trust.get_trust(ctx.name)
    if level == "untrusted":
        raise PermissionError(f"plugin {ctx.name!r} has trust=untrusted; cannot mount hook")

    kind = EVENTS[hook.event].kind
    if hook.entry:
        from openprogram.runtime.events.hook_handlers import subscriber
        entry = dict(hook.entry)
        if hook.fail_closed and not hook.run_async:
            entry["fail_closed"] = True
        if kind == "gate" and hook.run_async and entry.get("type") in ("http", "agent"):
            made = subscriber(
                entry,
                "notify",
                f"plugin {ctx.name}: {hook.event}",
                allow_env_expansion=False,
            )
            if made is None:
                return ""
            _, function = made
            _register_gate(
                ctx,
                hook.event,
                lambda event: function(event) if _matches(hook, event) else None,
                fail_closed=False,
                priority=hook.priority,
            )
            return ""
        made = subscriber(
            entry,
            kind,
            f"plugin {ctx.name}: {hook.event}",
            allow_env_expansion=False,
        )
        if made is None:
            return ""
        how, function = made
        if how == "gate":
            _register_gate(
                ctx,
                hook.event,
                lambda event: function(event) if _matches(hook, event) else None,
                fail_closed=hook.fail_closed,
                priority=hook.priority,
            )
        else:
            ctx.on(hook.event, lambda event: function(event) if _matches(hook, event) else None)
        return ""
    if kind == "transform":
        _log.warning("plugin %s: %s rewrites a value; a shell hook cannot, skipped",
                     ctx.name, hook.event)
        return ""
    if level == "community":
        eff_sandbox = os.environ.get("OPENPROGRAM_PLUGIN_HOOK_SANDBOX", "required").strip().lower() or "required"
    else:
        eff_sandbox = "auto"
    if eff_sandbox == "required" and (missing := _sandbox_missing(hook)):
        _log.warning("plugin %s: %s hook not mounted: %s", ctx.name, hook.event, missing)
        return (f"command hooks do not run: those of a community plugin need the OS sandbox. {missing}. "
                f"To run them without a sandbox, set {ctx.name} to verified in {paths.trust_file()} "
                "and reload the plugin")
    plugin_root = str(getattr(ctx, "root", "") or "").strip()
    # What it keeps across updates is its own to write, also in the sandbox.
    data = str(paths.data_dir(ctx.name)) if plugin_root else ""
    if data:
        os.makedirs(data, exist_ok=True)
    w_roots = tuple(filter(None, (data, plugin_root if level != "community" else "")))
    hook_cwd = _community_hook_cwd() if level == "community" else (plugin_root or None)
    extra_env = {"CLAUDE_PLUGIN_ROOT": plugin_root, "PLUGIN_ROOT": plugin_root,
                 "CLAUDE_PLUGIN_DATA": data} if plugin_root else None
    args = None if hook.args is None else list(hook.args)
    if kind == "gate":
        if hook.run_async:
            notify = make_shell_notifier(
                hook.command,
                hook.timeout,
                shell=hook.shell,
                args=args,
                powershell_command=hook.powershell_command,
                placed=hook.placed,
                sandbox=eff_sandbox,
                trust_level=level,
                writable_roots=w_roots,
                network_domains=(),
                cwd=hook_cwd,
                extra_env=extra_env,
            )
            _register_gate(
                ctx,
                hook.event,
                lambda event: notify(event) if _matches(hook, event) else None,
                fail_closed=False,
                priority=hook.priority,
            )
        else:
            gate = make_shell_gate(
                hook.command,
                hook.timeout,
                shell=hook.shell,
                args=args,
                powershell_command=hook.powershell_command,
                placed=hook.placed,
                sandbox=eff_sandbox,
                trust_level=level,
                writable_roots=w_roots,
                network_domains=(),
                cwd=hook_cwd,
                extra_env=extra_env,
                fail_closed=hook.fail_closed,
            )
            _register_gate(
                ctx,
                hook.event,
                lambda event: gate(event) if _matches(hook, event) else None,
                fail_closed=hook.fail_closed,
                priority=hook.priority,
            )
    else:
        notify = make_shell_notifier(
            hook.command,
            hook.timeout,
            shell=hook.shell,
            args=args,
            powershell_command=hook.powershell_command,
            placed=hook.placed,
            sandbox=eff_sandbox,
            trust_level=level,
            writable_roots=w_roots,
            network_domains=(),
            cwd=hook_cwd,
            extra_env=extra_env,
        )
        ctx.on(hook.event, lambda event: notify(event) if _matches(hook, event) else None)
    return ""


__all__ = ["CLAUDE_EVENTS", "CommandHook", "command_hooks", "mount"]
