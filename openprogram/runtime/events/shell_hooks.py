"""Config-driven shell subscribers (Claude Code hooks exit-code protocol).

The top-level ``hooks`` key in config.json (``state.settings`` setting
``hooks``) maps event type → list of ``{"command": str, "timeout": s?}``.
An entry with ``"type": "http"`` or ``"type": "prompt"`` posts the event to
a URL or has the model judge it instead (``hook_handlers.py``).
:func:`install_config_hooks` reads it at worker start and registers
each command on the bus: gate-kind events get a synchronous shell gate,
notify-kind events get a background runner. A running worker reads it again
when config.json changes (``operations/worker/config_reloader.py``).

Protocol (the Event arrives as JSON on the command's stdin):

* gate — exit 0 allows; exit 2 denies with stderr as the reason; any other
  exit code, and a timeout, is fail-open with a warning. After a tool ran
  (``tool.finished``) there is nothing left to deny: the reason is attached to
  the result the model reads. What a command prints on ``turn.before`` and
  ``session.context`` goes beside the message (:data:`PRINTS_CONTEXT`).
* notify — runs on a daemon thread, exit code ignored, failures logged.

An entry with ``"matcher": "Bash|Edit"`` runs only for the tools it names, by
Claude Code's names or OpenProgram's (``claude_hooks.matches``). The command
starts in the conversation's folder, which ``CLAUDE_PROJECT_DIR`` names, and
reads Claude Code's input fields beside the event's own
(``claude_hooks.hook_input``), so a hook written for Claude Code runs as it is.
``"async": true`` runs the command of a gate event in the background; it then
decides nothing. ``"if": "Bash(git *)"`` narrows a tool event to the calls the
permission rule names. ``"enabled": false`` keeps an entry without running it,
``"cwd"`` is the folder its command starts in, and ``"fail_closed": true``
refuses the action when the command cannot run, times out or ends with another
code; it has no effect on ``turn.stop`` and ``session.context``, where there is nothing to refuse. ``"cursor_event"`` marks a command written for Cursor
(``cursor_hooks``).

An entry may say which language its command is written in, as Claude Code
hooks do: ``"shell": "bash"`` (the default) or ``"shell": "powershell"``.
With ``"args": [...]`` the entry runs ``[command, *args]`` directly, through
no shell at all, so no quoting rule applies.

The command runs in ``/bin/sh`` on macOS and Linux (``pwsh`` for a
PowerShell hook). On Windows a bash hook runs in the host's bash (Git Bash,
found as ``host._platform.command_shell`` finds it) and a PowerShell hook in
PowerShell, never ``cmd.exe``, so exit code 2 arrives as 2. A bash hook on a
Windows host without bash runs in PowerShell instead and the conversation is
told once (``hook_shell_fallback``) how to fix it. A hook that cannot run
still allows the action. The event and the hook's output are UTF-8 on every
platform.
"""
from __future__ import annotations

import inspect
import json
import logging
import os
import re
import shlex
import weakref
import subprocess
import sys
import threading
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor

from openprogram.runtime.events.registry import CONTINUES, EVENTS

_log = logging.getLogger(__name__)

_HOOK_ENV_ALLOW = frozenset({
    "PATH", "HOME", "SHELL", "USER", "LOGNAME", "TERM", "TMPDIR", "TMP",
    "TEMP", "TZ", "PWD", "OLDPWD", "LANG", "LANGUAGE", "COLUMNS", "LINES",
    "CLAUDE_PLUGIN_ROOT", "PLUGIN_ROOT",
})
_HOOK_ENV_ALLOW_PREFIXES = ("LC_", "XDG_")
_DANGEROUS_HOOK_ENV_KEYS = frozenset({
    "LD_PRELOAD", "LD_LIBRARY_PATH", "LD_AUDIT",
    "DYLD_INSERT_LIBRARIES", "DYLD_LIBRARY_PATH", "DYLD_FRAMEWORK_PATH",
    "PYTHONPATH", "PYTHONHOME", "PYTHONSTARTUP",
    "NODE_OPTIONS", "RUBYOPT", "PERL5OPT",
    "BASH_ENV", "ENV", "CDPATH", "IFS", "GLOBIGNORE",
    "HTTP_PROXY", "http_proxy", "HTTPS_PROXY", "https_proxy",
    "ALL_PROXY", "all_proxy", "NO_PROXY", "no_proxy",
    "OPENPROGRAM_MASTER_KEY",
})
_SECRET_HOOK_ENV_RE = re.compile(
    r"(^AWS_|^AZURE_|^GCP_|GOOGLE_APPLICATION_CREDENTIALS|_?(API_?KEY|TOKEN|PASSWORD|PASSWD|PRIVATE_?KEY|SECRET|CREDENTIALS?)$)",
    re.IGNORECASE,
)


def _scrub_hook_env(
    raw_env: dict[str, str] | os._Environ[str],
    *,
    extra_vars: dict[str, str] | None = None,
) -> dict[str, str]:
    """Build a minimal allowlisted environment stripping loader injection and secret keys.

    Windows reads variable names without regard to case, so they are compared
    in upper case there, and what Windows gives every program is kept: without
    it neither PowerShell nor a socket works.
    """
    allow = _HOOK_ENV_ALLOW
    windows = sys.platform == "win32"
    if windows:
        from openprogram.host._platform.environment import WINDOWS_SYSTEM_VARIABLES
        allow = allow | WINDOWS_SYSTEM_VARIABLES
    clean: dict[str, str] = {}
    for k, v in raw_env.items():
        name = k.upper() if windows else k
        if name in _DANGEROUS_HOOK_ENV_KEYS or _SECRET_HOOK_ENV_RE.search(k):
            continue
        if name in allow or any(name.startswith(p) for p in _HOOK_ENV_ALLOW_PREFIXES):
            clean[k] = str(v)
    if extra_vars:
        for ek, ev in extra_vars.items():
            name = ek.upper() if windows else ek
            if name in _DANGEROUS_HOOK_ENV_KEYS or _SECRET_HOOK_ENV_RE.search(ek):
                continue
            clean[ek] = str(ev)
    return clean

DEFAULT_SHELL_TIMEOUT_S = 60
#: Gate events that come after what they are about: a hook that cannot run there holds nothing back.
AFTERWARDS = frozenset({"tool.finished", "tool.finished_with_error", "session.context"}) | CONTINUES
#: Gate events where what a command prints is context for the model, without JSON around it.
PRINTS_CONTEXT = frozenset({"turn.before", "session.context"})
_MAX_HOOK_TIMEOUT_S = 300.0
_MIN_HOOK_TIMEOUT_S = 0.1
MAX_HOOK_OUTPUT_CHARS = 50_000
_NOTIFY_MAX_WORKERS = 8
_NOTIFY_MAX_PENDING = 128
_notify_pool: ThreadPoolExecutor | None = None
_notify_pool_lock = threading.Lock()
_notify_semaphore = threading.BoundedSemaphore(_NOTIFY_MAX_PENDING)


def clamp_hook_timeout(raw, default: float = DEFAULT_SHELL_TIMEOUT_S) -> float:
    """Normalize a configured hook timeout into ``[0.1s, 300s]``."""
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return default
    if value <= 0:
        return default
    return max(_MIN_HOOK_TIMEOUT_S, min(value, _MAX_HOOK_TIMEOUT_S))


def submit_hook_notify(fn, label: str) -> bool:
    """Run a background hook notifier on a shared bounded thread pool."""
    if not _notify_semaphore.acquire(blocking=False):
        _log.warning("hook notify backlog full (%d pending); dropping %s",
                     _NOTIFY_MAX_PENDING, label)
        return False
    global _notify_pool
    with _notify_pool_lock:
        if _notify_pool is None:
            _notify_pool = ThreadPoolExecutor(
                max_workers=_NOTIFY_MAX_WORKERS,
                thread_name_prefix="event-hook-notify",
            )
        pool = _notify_pool

    def _run() -> None:
        try:
            fn()
        finally:
            _notify_semaphore.release()

    try:
        pool.submit(_run)
        return True
    except Exception:
        _notify_semaphore.release()
        _log.warning("hook notify submission failed (%s)", label, exc_info=True)
        return False


def _event_json(ev, cursor_event: str = "") -> str:
    from openprogram.runtime.events import claude_hooks, cursor_hooks
    fields = cursor_hooks.hook_input(cursor_event, ev) if cursor_event else claude_hooks.hook_input(ev)
    return json.dumps(
        {**fields, "id": ev.id, "ts": ev.ts, "type": ev.type, "origin": ev.origin,
         "payload": ev.payload, "metadata": ev.metadata},
        ensure_ascii=False, default=str,
    )


SHELLS = ("bash", "powershell")
#: The variable Claude Code names the conversation's folder in for a hook.
_PROJECT_DIR = "CLAUDE_PROJECT_DIR"
#: The same for a hook written for Cursor.
_CURSOR_PROJECT_DIR = "CURSOR_PROJECT_DIR"
FALLBACK_NOTICE = (
    "A hook written for bash ran in PowerShell, because this computer has no bash. "
    "Install Git for Windows, give the hook \"shell\": \"powershell\", or write it as "
    "\"command\" plus \"args\" so it runs without a shell."
)
#: A plugin hook's ``command`` and ``args`` for the paths its directory and its data folder have where the hook runs.
Placed = Callable[[str, str], tuple[str, list[str] | None]]
_told: set[str] = set()
_told_lock = threading.Lock()


def _session_of(ev) -> str:
    metadata = getattr(ev, "metadata", None) or {}
    payload = getattr(ev, "payload", None) or {}
    return str(metadata.get("session") or (payload.get("session_id") if isinstance(payload, dict) else "") or "")


def entry_shell(entry: dict, where: str) -> tuple[str, list[str] | None] | None:
    """The ``shell`` and ``args`` of a hook entry, or ``None`` for args that cannot be run.

    ``where`` names the entry in the log.
    """
    shell = entry.get("shell") or "bash"
    if shell not in SHELLS:
        _log.warning("%s entry names shell %r; it runs in bash", where, shell)
        shell = "bash"
    args = entry.get("args")
    if args is not None and not (isinstance(args, list) and all(isinstance(a, str) for a in args)):
        _log.warning("%s entry has args that are not a list of strings; entry skipped", where)
        return None
    return shell, args


def sandbox_shell_reason(shell: str, args: list[str] | tuple[str, ...] | None = None) -> str:
    """Why the OS sandbox cannot run a hook written for ``shell`` here, or ``""``.

    On Windows the sandbox runs a command in its own shell: bash inside WSL2,
    where there is no Windows PowerShell. A hook with ``args`` needs no shell.
    """
    if sys.platform != "win32" or shell != "powershell" or args is not None:
        return ""
    from openprogram.host._platform import command_shell
    profile = command_shell.resolve_shell(sandboxed=True)
    return "" if profile.is_powershell else f"the sandbox runs commands in {profile.name}, not in PowerShell"


def _windows_program(argv: list[str], cwd: str | None) -> list[str]:
    """The argv that starts a hook's ``[command, *args]`` on Windows.

    ``CreateProcess`` starts only an ``.exe`` by its bare name, not a batch
    file such as ``npx.cmd``, and looks for a relative path in the worker's
    folder instead of ``cwd``.
    """
    from openprogram.host._platform.terminal import executable_cmd

    program = argv[0]
    if cwd and os.path.dirname(program):
        program = os.path.join(cwd, program)
    return executable_cmd([program, *argv[1:]])


def _placed_in_wsl(placed: Placed, extra_env: dict[str, str]) -> tuple[str, list[str] | None, str]:
    """A plugin hook's ``command`` and ``args`` for the bash inside WSL2, and the exports it needs.

    That bash names the plugin's folder ``/mnt/c/...`` and gets none of the
    Windows process's variables.
    """
    from openprogram.host._platform.environment import windows_path_to_wsl
    from openprogram.host.sandbox import SandboxUnavailable

    folders = {}
    for name, path in extra_env.items():
        try:
            folders[name] = windows_path_to_wsl(path)
        except RuntimeError as exc:
            if name in (_PROJECT_DIR, _CURSOR_PROJECT_DIR):
                continue  # The conversation's folder is told where it can be; the hook runs without it.
            raise SandboxUnavailable(str(exc)) from exc
    exports = " ".join(f"{name}={shlex.quote(path)}" for name, path in folders.items())
    return (*placed(folders["CLAUDE_PLUGIN_ROOT"], folders.get("CLAUDE_PLUGIN_DATA", "")), f"export {exports}\n")


def _tell_fallback_once(ev) -> None:
    """Say once per conversation that a bash hook ran in PowerShell."""
    session = _session_of(ev)
    with _told_lock:
        if session in _told:
            return
        _told.add(session)
    _log.warning("hook_shell_fallback (session %s): %s", session or "-", FALLBACK_NOTICE)
    from openprogram.runtime.events.bus import emit_ws_frame
    emit_ws_frame({"type": "hook_shell_fallback",
                   "data": {"session_id": session or None, "message": FALLBACK_NOTICE}})


def _truncate_hook_text(text: str, limit: int = MAX_HOOK_OUTPUT_CHARS) -> str:
    """Cap hook output returned into a turn or gate reason at *limit* chars."""
    if len(text) <= limit:
        return text
    return f"{text[:limit]}\n…[hook output truncated; {len(text)} chars total]"


def _run_hook(
    command: str,
    payload: str,
    timeout_s: float,
    *,
    shell: str = "bash",
    args: list[str] | None = None,
    powershell_command: str = "",
    placed: Placed | None = None,
    ev=None,
    sandbox: str = "off",
    trust_level: str = "verified",
    writable_roots: tuple[str, ...] = (),
    network_domains: tuple[str, ...] = (),
    cwd: str | None = None,
    extra_env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess:
    eff_sandbox = str(sandbox or "off").strip().lower()
    if eff_sandbox not in {"off", "auto", "required"}:
        eff_sandbox = "off"
    eff_trust = str(trust_level or "verified").strip().lower() or "verified"
    should_scrub = eff_sandbox != "off" or eff_trust != "verified"

    from openprogram.runtime.events.claude_hooks import project_dir
    folder = project_dir(ev) if ev is not None else ""
    if folder:
        extra_env = {**(extra_env or {}), _PROJECT_DIR: folder, _CURSOR_PROJECT_DIR: folder}
        cwd = cwd or folder
    argv: str | list[str] = command
    if should_scrub:
        base_env = _scrub_hook_env(os.environ, extra_vars=extra_env)
    else:
        base_env = {**os.environ, **extra_env} if extra_env else None
    use_shell, env = True, base_env
    added: tuple[str, ...] = ()
    flags = 0
    if sys.platform == "win32":
        from openprogram.host._platform import command_shell
        from openprogram.host._platform.process_ownership import no_window_creation_flags
        flags = no_window_creation_flags()
    if args is not None:
        argv, use_shell = [command, *args], False
    elif sys.platform == "win32":
        from openprogram.host.backend.local import host_shell_invocation
        host = command_shell.host_shell()
        host_command = command
        if shell == "powershell":
            profile = host if host.is_powershell else command_shell.windows_powershell()
        else:
            profile = host
            if host.is_powershell:
                _tell_fallback_once(ev)
                host_command = powershell_command or command
        # The invocation adds variables of its own; Git Bash reads the command
        # from one. So the environment is scrubbed before it, never after.
        argv, use_shell, env = host_shell_invocation(host_command, base_env, profile=profile)
    elif shell == "powershell":
        import shutil
        from openprogram.host._platform.terminal import powershell_invocation
        pwsh = shutil.which("pwsh")
        if pwsh is None:
            raise FileNotFoundError("a PowerShell hook needs pwsh on this computer")
        # The source travels in a variable here too.
        argv, env = powershell_invocation(pwsh, command, base_env)
        use_shell = False
        added = tuple(name for name in env if base_env is not None and name not in base_env)
        # Its source reads the plugin's folder from these, so the sandbox keeps them.
        added += tuple(extra_env or ())

    run_cwd = cwd if cwd and os.path.isdir(cwd) else None
    find_program = args is not None and sys.platform == "win32"
    if eff_sandbox != "off":
        from openprogram.host.sandbox import SandboxPolicy, SandboxUnavailable, wrap_command
        from openprogram.host.sandbox.network_policy import parse_domains

        clean_domains = tuple(str(d).strip() for d in (network_domains or ()) if str(d).strip())
        if clean_domains:
            policy = SandboxPolicy(
                writable_roots=tuple(writable_roots or ()),
                pass_env=added,
                network=True,
                network_domains=parse_domains({d: "allow" for d in clean_domains}),
            )
        else:
            policy = SandboxPolicy(
                writable_roots=tuple(writable_roots or ()),
                pass_env=added,
                network=False,
                network_domains=None,
            )
        try:
            if reason := sandbox_shell_reason(shell, args):
                raise SandboxUnavailable(reason)
            if sys.platform == "win32":
                sandbox_shell = command_shell.resolve_shell(sandboxed=True)
                exports = ""
                if sandbox_shell.kind == "wsl-bash" and placed is not None and extra_env:
                    command, args, exports = _placed_in_wsl(placed, extra_env)
                wrapped_cmd = exports + (
                    command if args is None else sandbox_shell.program_line([command, *args]))
            elif isinstance(argv, list):
                wrapped_cmd = shlex.join(argv)
            else:
                wrapped_cmd = command
            argv, use_shell = wrap_command(wrapped_cmd, run_cwd or os.getcwd(), policy=policy)
            if sys.platform == "win32":
                # The sandbox's own shell runs the command, not the host shell.
                env, find_program = base_env, False
        except SandboxUnavailable as exc:
            if eff_sandbox == "required":
                raise
            _log.warning("plugin hook OS sandbox unavailable (auto fallback w/ scrubbed env): %s", exc)
    if find_program:
        argv = _windows_program(argv, run_cwd)

    from openprogram.host._platform.process_ownership import run_with_deadline

    return run_with_deadline(
        argv,
        shell=use_shell,
        env=env,
        cwd=run_cwd,
        input=payload,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout_s,
        creationflags=flags,
    )


def make_shell_gate(
    command: str,
    timeout_s: float = DEFAULT_SHELL_TIMEOUT_S,
    *,
    shell: str = "bash",
    args: list[str] | None = None,
    powershell_command: str = "",
    placed: Placed | None = None,
    sandbox: str = "off",
    trust_level: str = "verified",
    writable_roots: tuple[str, ...] = (),
    network_domains: tuple[str, ...] = (),
    cwd: str | None = None,
    extra_env: dict[str, str] | None = None,
    cursor_event: str = "",
    fail_closed: bool = False,
):
    """A gate function backed by a shell command.

    ``powershell_command`` is what a bash hook runs in PowerShell where the
    host has no bash, when its text differs there. ``placed`` gives a plugin
    hook's command for the sandbox of Windows, which names the plugin's folder
    differently. ``cursor_event`` is the event of Cursor the command was
    written for. ``fail_closed`` refuses what the command could not check.
    """
    def not_checked(ev, why: str) -> str | None:
        return f"hook {command} {why}" if fail_closed and getattr(ev, "type", "") not in CONTINUES else None

    def gate(ev):
        from openprogram.runtime.events import cursor_hooks
        from openprogram.runtime.events.hook_protocol import (
            MAX_HOOK_CONTEXT_CHARS,
            HookDirective,
            parse_hook_json_output,
            record_hook_directive,
        )
        try:
            proc = _run_hook(
                command,
                _event_json(ev, cursor_event),
                timeout_s,
                shell=shell,
                args=args,
                powershell_command=powershell_command,
                placed=placed,
                ev=ev,
                sandbox=sandbox,
                trust_level=trust_level,
                writable_roots=writable_roots,
                network_domains=network_domains,
                cwd=cwd,
                extra_env=extra_env,
            )
        except subprocess.TimeoutExpired:
            _log.warning("shell gate timed out after %ss (%s): %s",
                         timeout_s, "fail-closed" if fail_closed else "fail-open", command)
            return not_checked(ev, f"timed out after {timeout_s:g} seconds")
        except Exception as exc:  # noqa: BLE001 — broken hook fails open EXCEPT required sandbox denial
            from openprogram.host.sandbox import SandboxUnavailable

            if isinstance(exc, SandboxUnavailable) and getattr(ev, "type", "") not in AFTERWARDS:
                _log.warning("sandboxed shell gate blocked (fail-closed): %s: %s", command, exc)
                return f"plugin hook blocked: OS sandbox required ({exc})"
            _log.warning("shell gate failed to run (%s): %s: %s",
                         "fail-closed" if fail_closed else "fail-open", command, exc)
            return not_checked(ev, f"did not run: {exc}")
        if proc.returncode == 0:
            printed = proc.stdout or ""
            directive = (cursor_hooks.directive(cursor_event, printed, command) if cursor_event
                         else parse_hook_json_output(printed, hook_name=command))
            if directive is None and not cursor_event and printed.strip() and getattr(ev, "type", "") in PRINTS_CONTEXT:
                directive = HookDirective(
                    additional_context=_truncate_hook_text(printed.strip(), MAX_HOOK_CONTEXT_CHARS), hook_name=command)
            if directive is not None:
                record_hook_directive(ev, directive)
                if directive.decision == "deny":
                    return directive.reason or f"denied by hook: {command}"
            return None
        if proc.returncode == 2:
            directive = (cursor_hooks.directive(cursor_event, proc.stdout or "", command) if cursor_event
                         else parse_hook_json_output(proc.stdout or "", hook_name=command))
            if directive is not None:
                record_hook_directive(ev, directive)
                if directive.reason:
                    return _truncate_hook_text(directive.reason)
            reason = (proc.stderr or "").strip()
            return _truncate_hook_text(reason) if reason else f"denied by hook: {command}"
        _log.warning("shell gate exited %s (%s): %s",
                     proc.returncode, "fail-closed" if fail_closed else "fail-open", command)
        return not_checked(ev, f"ended with code {proc.returncode}")

    return gate


def make_shell_notifier(
    command: str,
    timeout_s: float = DEFAULT_SHELL_TIMEOUT_S,
    *,
    shell: str = "bash",
    args: list[str] | None = None,
    powershell_command: str = "",
    placed: Placed | None = None,
    sandbox: str = "off",
    trust_level: str = "verified",
    writable_roots: tuple[str, ...] = (),
    network_domains: tuple[str, ...] = (),
    cwd: str | None = None,
    extra_env: dict[str, str] | None = None,
    cursor_event: str = "",
):
    """A notify subscriber backed by a shell command — never blocks the
    emitter."""
    bounded_timeout = clamp_hook_timeout(timeout_s)

    def notify(ev):
        payload = _event_json(ev, cursor_event)

        def _run() -> None:
            try:
                proc = _run_hook(
                    command,
                    payload,
                    bounded_timeout,
                    shell=shell,
                    args=args,
                    powershell_command=powershell_command,
                    placed=placed,
                    ev=ev,
                    sandbox=sandbox,
                    trust_level=trust_level,
                    writable_roots=writable_roots,
                    network_domains=network_domains,
                    cwd=cwd,
                    extra_env=extra_env,
                )
                if proc.returncode != 0:
                    _log.info("shell notifier exited %s: %s",
                              proc.returncode, command)
            except Exception as exc:  # noqa: BLE001
                _log.warning("shell notifier failed: %s: %s", command, exc)

        submit_hook_notify(_run, command)

    return notify


def _cursor_event(entry: dict) -> str:
    from openprogram.runtime.events.cursor_hooks import CURSOR_EVENTS

    name = entry.get("cursor_event")
    return name if isinstance(name, str) and name in CURSOR_EVENTS else ""


def _wrap_entry_match(fn, entry: dict):
    match = entry.get("when") or entry.get("match")
    match = match if isinstance(match, dict) else {}
    matcher = str(entry.get("matcher") or "")
    condition = entry.get("if")
    cursor_event = _cursor_event(entry)
    if not match and not matcher and not condition and not cursor_event:
        return fn
    from openprogram.runtime.events.claude_hooks import condition_holds, matches
    from openprogram.runtime.events.cursor_hooks import LOOP_LIMIT, fits, spent
    from openprogram.runtime.events.hook_match import matches_condition

    def _filtered(ev):
        chosen = fits(cursor_event, matcher, ev) if cursor_event else matches(matcher, ev)
        if chosen and cursor_event and spent(cursor_event, entry.get("loop_limit", LOOP_LIMIT), ev):
            return None
        if not chosen or not matches_condition(ev, match) or not condition_holds(condition, ev):
            return None
        return fn(ev)

    return _filtered


_CONFIG_HOOK_UNSUBS: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()
_NON_WEAK_HOOK_UNSUBS: dict[int, list] = {}
#: Of each bus, by project folder: the hooks read from its file, and what takes their subscribers off again.
_PROJECT_HOOK_UNSUBS: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()
_NON_WEAK_PROJECT_HOOK_UNSUBS: dict[int, dict[str, tuple[dict, list]]] = {}
_CONFIG_HOOKS_LOCK = threading.Lock()

PROJECT_HOOKS_RELPATH = ".openprogram/hooks.json"
_MAX_PROJECT_HOOKS_BYTES = 256 * 1024


def _entry_cwd(entry: dict) -> str | None:
    folder = entry.get("cwd")
    return os.path.expanduser(folder) if isinstance(folder, str) and folder.strip() else None


def _project_entry_cwd(entry: dict, scope_root) -> str:
    """Resolve a project hook's cwd, keeping it inside *scope_root*."""
    from pathlib import Path

    root = Path(scope_root).resolve()
    raw = entry.get("cwd")
    if not isinstance(raw, str) or not raw.strip():
        return str(root)
    cand = Path(os.path.expanduser(raw))
    if not cand.is_absolute():
        cand = root / cand
    try:
        resolved = cand.resolve()
        if resolved.is_dir() and resolved.is_relative_to(root):
            return str(resolved)
    except OSError:
        pass
    _log.warning("project hook cwd %r escapes project root %s; using project root", raw, root)
    return str(root)


def _parse_priority(entry: dict) -> int:
    raw = entry.get("priority")
    return 100 if raw is None else int(raw)


def _record_bus_unsubs(bus, unsubs: list) -> None:
    if not unsubs:
        return
    try:
        _CONFIG_HOOK_UNSUBS.setdefault(bus, []).extend(unsubs)
    except TypeError:
        _NON_WEAK_HOOK_UNSUBS.setdefault(id(bus), []).extend(unsubs)
        if len(_NON_WEAK_HOOK_UNSUBS) > 64:
            oldest = next(iter(_NON_WEAK_HOOK_UNSUBS))
            _NON_WEAK_HOOK_UNSUBS.pop(oldest, None)


def _bus_project_unsubs(bus) -> dict[str, tuple[dict, list]]:
    try:
        return _PROJECT_HOOK_UNSUBS.setdefault(bus, {})
    except TypeError:
        bucket = _NON_WEAK_PROJECT_HOOK_UNSUBS.setdefault(id(bus), {})
        if len(_NON_WEAK_PROJECT_HOOK_UNSUBS) > 64:
            oldest = next(iter(_NON_WEAK_PROJECT_HOOK_UNSUBS))
            _NON_WEAK_PROJECT_HOOK_UNSUBS.pop(oldest, None)
        return bucket


def _project_hooks_trusted(hooks_path, folder) -> bool:
    """Return True only when project-scoped hooks.json is inside *folder* and explicitly trusted."""
    from pathlib import Path

    try:
        resolved_folder = Path(folder).expanduser().resolve()
        resolved_file = Path(hooks_path).resolve()
        if not resolved_file.is_file() or not resolved_file.is_relative_to(resolved_folder):
            return False
    except OSError:
        return False

    from openprogram.state.store.project import folder_trust

    if folder_trust._all_are_the_owners():
        return True
    if folder_trust.agreed_to(hooks_path):
        return True
    if folder_trust.asks():
        # Surface the untrusted file in `folder_trust.review()` without trusting it.
        folder_trust.allows(hooks_path, note=True)
    return False


def _normalize_hooks_map(raw_map: dict, *, label: str) -> dict[str, list[dict]]:
    """Normalize a hooks mapping (accepting OpenProgram or Claude Code event names and matcher groups)."""
    if not isinstance(raw_map, dict) or not raw_map:
        return {}
    from openprogram.runtime.events.claude_hooks import CLAUDE_EVENTS
    inner = raw_map.get("hooks") if isinstance(raw_map.get("hooks"), dict) and len(raw_map) == 1 else raw_map
    if not isinstance(inner, dict):
        return {}
    normalized: dict[str, list[dict]] = {}
    for raw_event, entries in inner.items():
        if not isinstance(raw_event, str) or not isinstance(entries, list):
            continue
        event_type = CLAUDE_EVENTS.get(raw_event, raw_event)
        if event_type not in EVENTS:
            _log.warning("%s: unknown event type %r skipped", label, raw_event)
            continue
        bucket = normalized.setdefault(event_type, [])
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            nested = entry.get("hooks")
            if isinstance(nested, list):
                group_matcher = entry.get("matcher")
                group_if = entry.get("if")
                for sub in nested:
                    if not isinstance(sub, dict):
                        continue
                    merged = dict(sub)
                    if group_matcher and "matcher" not in merged:
                        merged["matcher"] = group_matcher
                    if group_if and "if" not in merged:
                        merged["if"] = group_if
                    bucket.append(merged)
            else:
                bucket.append(entry)
    return normalized


def load_project_hooks_config(project_dir: str | os.PathLike) -> dict[str, list[dict]]:
    """Load normalized hooks from a trusted ``<project>/.openprogram/hooks.json``.

    Returns ``{}`` when the file is missing, oversized, invalid, symlink-escaped,
    or not explicitly trusted by ``folder_trust``.
    """
    from pathlib import Path

    try:
        folder = Path(project_dir).expanduser().resolve()
    except OSError:
        return {}
    hooks_path = folder / PROJECT_HOOKS_RELPATH
    if not hooks_path.exists():
        return {}
    if not _project_hooks_trusted(hooks_path, folder):
        _log.debug("skipping untrusted project hooks at %s", hooks_path)
        return {}
    try:
        if hooks_path.stat().st_size > _MAX_PROJECT_HOOKS_BYTES:
            _log.warning("project hooks file %s exceeds %d bytes; skipped", hooks_path, _MAX_PROJECT_HOOKS_BYTES)
            return {}
        data = json.loads(hooks_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        _log.warning("failed reading project hooks %s: %s", hooks_path, exc)
        return {}
    return _normalize_hooks_map(data, label=f"project hooks ({hooks_path})")


def _wrap_project_scope(fn, scope_root, hooks_path, folder):
    """Run *fn* only for events belonging to *scope_root* (or its linked worktrees) while still trusted."""
    from pathlib import Path
    from openprogram.runtime.events.claude_hooks import project_dir as event_project_dir
    from openprogram.state.store.project import folder_trust

    expected_root = folder_trust.root_of(scope_root)

    def _scoped(ev):
        ev_dir = event_project_dir(ev)
        if not ev_dir:
            return None
        try:
            ev_path = Path(ev_dir).expanduser().resolve()
            ev_root = folder_trust.root_of(ev_path)
            if ev_root != expected_root and not ev_path.is_relative_to(expected_root):
                return None
        except OSError:
            return None
        if not _project_hooks_trusted(hooks_path, folder):
            return None
        return fn(ev)

    return _scoped


def _subscribe_gate(bus, event_type: str, gate_fn, *, name: str, fail_closed: bool, priority: int):
    kwargs: dict = {"name": name}
    try:
        params = inspect.signature(bus.subscribe_gate).parameters
    except (TypeError, ValueError):
        params = {}
    if "fail_closed" in params:
        kwargs["fail_closed"] = fail_closed
    if "priority" in params:
        kwargs["priority"] = priority
    return bus.subscribe_gate(event_type, gate_fn, **kwargs)


def _install_entries_on_bus(
    bus,
    hooks_config: dict | None,
    *,
    label: str = "hooks config",
    trust_level: str = "verified",
    allow_env_expansion: bool = True,
    scope_wrapper: Callable[[Callable], Callable] | None = None,
    cwd_resolver: Callable[[dict], str | None] = _entry_cwd,
) -> tuple[int, list]:
    if not hooks_config:
        return 0, []
    from openprogram.runtime.events.claude_hooks import CLAUDE_EVENTS

    count = 0
    new_unsubs: list = []
    for raw_event_type, entries in (hooks_config or {}).items():
        event_type = CLAUDE_EVENTS.get(raw_event_type, raw_event_type) if isinstance(raw_event_type, str) else raw_event_type
        spec = EVENTS.get(event_type)
        if spec is None:
            _log.warning("%s: unknown event type %r skipped "
                         "(registered types: %s)",
                         label, raw_event_type, ", ".join(sorted(EVENTS)))
            continue
        for entry in entries or []:
            if isinstance(entry, dict) and entry.get("enabled") is False:
                continue
            if isinstance(entry, dict) and entry.get("type") in ("http", "prompt", "agent"):
                from openprogram.runtime.events.hook_handlers import subscriber
                run_async = entry.get("async") is True
                effective_kind = (
                    "notify"
                    if spec.kind == "gate" and run_async and entry.get("type") in ("http", "agent")
                    else spec.kind
                )
                made = subscriber(
                    entry,
                    effective_kind,
                    f"{label}: {event_type}",
                    allow_env_expansion=allow_env_expansion,
                )
                if made is None:
                    continue
                how, function = made
                wrapped = _wrap_entry_match(function, entry)
                if scope_wrapper is not None:
                    wrapped = scope_wrapper(wrapped)
                if how == "gate" or (spec.kind == "gate" and run_async):
                    hook_name = str(entry.get("name") or f"{entry.get('type')}-hook").strip()
                    priority = _parse_priority(entry)
                    fail_closed = False if run_async else bool(entry.get("fail_closed", False))
                    unsub = _subscribe_gate(
                        bus, event_type, wrapped,
                        name=hook_name, fail_closed=fail_closed, priority=priority,
                    )
                    if callable(unsub):
                        new_unsubs.append(unsub)
                else:
                    unsub = bus.subscribe(wrapped, types={event_type})
                    if callable(unsub):
                        new_unsubs.append(unsub)
                count += 1
                continue
            command = (entry or {}).get("command")
            if not isinstance(command, str) or not command.strip():
                _log.warning("%s: %s entry without a command "
                             "skipped", label, event_type)
                continue
            timeout = clamp_hook_timeout(entry.get("timeout"), DEFAULT_SHELL_TIMEOUT_S)
            runs_in = entry_shell(entry, f"{label}: {event_type}")
            if runs_in is None:
                continue
            shell, args = runs_in
            if spec.kind == "transform":
                _log.warning("%s: %s rewrites a value; shell hooks "
                             "cannot, entry skipped", label, event_type)
                continue
            entry_dict = entry if isinstance(entry, dict) else {}
            if spec.kind == "gate":
                hook_name = str(entry_dict.get("name") or command.strip().split()[0]).strip()
                priority = _parse_priority(entry_dict)
                fail_closed = bool(entry_dict.get("fail_closed", False))
                # A background command starts when the gate is asked, and answers nothing.
                given = dict(
                    shell=shell,
                    args=args,
                    cwd=cwd_resolver(entry_dict),
                    cursor_event=_cursor_event(entry_dict),
                    trust_level=trust_level,
                )
                made = (make_shell_notifier(command, timeout, **given) if entry_dict.get("async") is True
                        else make_shell_gate(command, timeout, fail_closed=fail_closed, **given))
                gate_fn = _wrap_entry_match(made, entry_dict)
                if scope_wrapper is not None:
                    gate_fn = scope_wrapper(gate_fn)
                unsub = _subscribe_gate(
                    bus, event_type, gate_fn,
                    name=hook_name, fail_closed=fail_closed, priority=priority,
                )
                if callable(unsub):
                    new_unsubs.append(unsub)
            else:
                notify_fn = _wrap_entry_match(
                    make_shell_notifier(
                        command,
                        timeout,
                        shell=shell,
                        args=args,
                        cwd=cwd_resolver(entry_dict),
                        cursor_event=_cursor_event(entry_dict),
                        trust_level=trust_level,
                    ),
                    entry_dict,
                )
                if scope_wrapper is not None:
                    notify_fn = scope_wrapper(notify_fn)
                unsub = bus.subscribe(notify_fn, types={event_type})
                if callable(unsub):
                    new_unsubs.append(unsub)
            count += 1
    return count, new_unsubs


def install_project_hooks(project_dir: str | os.PathLike, *, bus=None) -> int:
    """Have *bus* run the hooks that the trusted ``.openprogram/hooks.json`` holds now, and how many they are.

    Hooks installed from an earlier text are replaced, and those of a file that is gone or not trusted
    are taken off. Nothing changes while the file holds what is installed. A linked worktree without
    hooks of its own has those of its main checkout."""
    from pathlib import Path
    from openprogram.state.store.project import folder_trust

    if bus is None:
        from openprogram.runtime.events.bus import get_event_bus
        bus = get_event_bus()
    folder = Path(project_dir).expanduser().resolve()
    scope_root = folder_trust.root_of(folder)
    hooks_path = folder / PROJECT_HOOKS_RELPATH
    key = _project_key(folder)

    with _CONFIG_HOOKS_LOCK:
        bucket = _bus_project_unsubs(bus)
        hooks_map = load_project_hooks_config(folder)
        if not hooks_map and key != str(folder):
            folder = Path(key)
            hooks_path = folder / PROJECT_HOOKS_RELPATH
            hooks_map = load_project_hooks_config(folder)
        installed, old = bucket.get(key, ({}, []))
        if hooks_map == installed:
            return len(old)
        count, unsubs = _install_entries_on_bus(
            bus,
            hooks_map,
            label=f"project hooks ({hooks_path})",
            trust_level="project",
            allow_env_expansion=False,
            scope_wrapper=lambda fn: _wrap_project_scope(fn, scope_root, hooks_path, folder),
            cwd_resolver=lambda entry: _project_entry_cwd(entry, scope_root),
        )
        # After the new ones: an event of another conversation finds the one or the other.
        for unsub in old:
            try:
                unsub()
            except Exception:
                _log.debug("failed unregistering previous project hook", exc_info=True)
        if hooks_map:
            bucket[key] = (hooks_map, unsubs)
        else:
            bucket.pop(key, None)
        return count


def _project_key(folder) -> str:
    """A linked worktree has the hooks of its main checkout: both are one project."""
    from openprogram.state.store.project import folder_trust

    return str(folder_trust.main_place(folder))


def install_hooks_of_conversation(session_id: str, *, bus=None) -> int:
    """:func:`install_project_hooks` for the project of a conversation that starts a turn, so a file that
    was trusted or changed since the last one counts, and so does a project made while the worker runs."""
    from openprogram.state.paths import configured_workdir
    from openprogram.state.store.project import project_store

    project = project_store.project_for_session(session_id)
    at_home = project is None or project.is_default
    if not at_home and not project_store.folder_is_here(project):
        return 0
    folder = configured_workdir() if at_home else project.path
    return install_project_hooks(folder, bus=bus) if folder else 0


def uninstall_project_hooks(project_dir: str | os.PathLike, *, bus=None) -> int:
    """Unsubscribe any project-scoped hooks installed for *project_dir* on *bus*."""
    from pathlib import Path

    if bus is None:
        from openprogram.runtime.events.bus import get_event_bus
        bus = get_event_bus()
    key = _project_key(Path(project_dir).expanduser().resolve())
    with _CONFIG_HOOKS_LOCK:
        _installed, old = _bus_project_unsubs(bus).pop(key, ({}, []))
    for unsub in old:
        try:
            unsub()
        except Exception:
            _log.debug("failed unregistering project hook", exc_info=True)
    return len(old)


def _candidate_project_hook_folders() -> list:
    """Return local project / workdir folders that contain ``.openprogram/hooks.json``.

    Avoids importing ``project_store`` or ``folder_trust`` during worker startup
    when no registered project defines project-scoped hooks.
    """
    from pathlib import Path

    folders: list[Path] = []
    seen: set[Path] = set()

    def _add_if_hooks(raw_path: object) -> None:
        if not isinstance(raw_path, str) or not raw_path.strip():
            return
        try:
            cand = Path(raw_path).expanduser()
            if not (cand / PROJECT_HOOKS_RELPATH).exists():
                return
            resolved = cand.resolve()
        except OSError:
            return
        if resolved not in seen and resolved.is_dir():
            seen.add(resolved)
            folders.append(resolved)

    loaded_store = sys.modules.get("openprogram.state.store.project.project_store")
    if loaded_store is not None:
        try:
            for proj in loaded_store.list_projects():
                if not getattr(proj, "path", None) or not loaded_store.folder_is_here(proj):
                    continue
                _add_if_hooks(proj.path)
        except Exception:
            _log.debug("could not enumerate registered projects for project hooks", exc_info=True)
    else:
        try:
            from openprogram.state.paths import get_state_dir

            projects_dir = Path(get_state_dir()) / "projects"
            if projects_dir.is_dir():
                deferred_remote: list[str] = []
                for entry in projects_dir.iterdir():
                    if not entry.is_dir():
                        continue
                    record_path = entry / "project.json"
                    if not record_path.is_file():
                        continue
                    try:
                        row = json.loads(record_path.read_text(encoding="utf-8"))
                    except (OSError, ValueError):
                        continue
                    if not isinstance(row, dict):
                        continue
                    raw_path = row.get("path")
                    if not isinstance(raw_path, str) or not raw_path.strip():
                        continue
                    machine_id = str(row.get("machine_id") or "").strip()
                    if not machine_id or machine_id == "local":
                        _add_if_hooks(raw_path)
                    else:
                        try:
                            if (Path(raw_path).expanduser() / PROJECT_HOOKS_RELPATH).exists():
                                deferred_remote.append(str(row.get("id") or entry.name))
                        except OSError:
                            pass
                if deferred_remote:
                    from openprogram.state.store.project import project_store

                    for proj in project_store.list_projects():
                        if getattr(proj, "id", None) in deferred_remote and project_store.folder_is_here(proj):
                            _add_if_hooks(getattr(proj, "path", None))
        except Exception:
            _log.debug("could not scan registered projects for project hooks", exc_info=True)

    try:
        from openprogram.state.paths import configured_workdir

        wd = configured_workdir()
        if wd:
            _add_if_hooks(wd)
    except Exception:
        _log.debug("could not read configured_workdir for project hooks", exc_info=True)

    return folders


def install_registered_project_hooks(bus=None) -> int:
    """Load trusted ``.openprogram/hooks.json`` for every registered local project and configured workdir."""
    folders = _candidate_project_hook_folders()
    if not folders:
        return 0
    if bus is None:
        from openprogram.runtime.events.bus import get_event_bus
        bus = get_event_bus()
    total = 0
    for folder in folders:
        total += install_project_hooks(folder, bus=bus)
    return total


def install_config_hooks(bus=None, hooks_config: dict | None = None) -> int:
    """Register the user's config.json ``hooks`` (and trusted project hooks when loading from config) on the bus.

    Unknown event types are skipped with a warning. Returns the number of
    subscribers registered.
    """
    if bus is None:
        from openprogram.runtime.events.bus import get_event_bus
        bus = get_event_bus()
    from_live_config = hooks_config is None
    with _CONFIG_HOOKS_LOCK:
        count = _install_config_hooks_locked(bus=bus, hooks_config=hooks_config)
    if from_live_config:
        count += install_registered_project_hooks(bus=bus)
    return count


def _install_config_hooks_locked(bus, hooks_config: dict | None = None) -> int:
    if hooks_config is None:
        from openprogram.state.user import config as user_config
        hooks_config = user_config.read_config().get("hooks") or {}

    count, new_unsubs = _install_entries_on_bus(bus, hooks_config, label="hooks config")
    _record_bus_unsubs(bus, new_unsubs)
    return count


def reload_config_hooks(bus=None, hooks_config: dict | None = None) -> int:
    """Atomically unsubscribe previously installed config hooks on *bus* and reinstall."""
    if bus is None:
        from openprogram.runtime.events.bus import get_event_bus
        bus = get_event_bus()
    from_live_config = hooks_config is None
    stale_project_unsubs: list = []
    with _CONFIG_HOOKS_LOCK:
        try:
            old = _CONFIG_HOOK_UNSUBS.pop(bus, [])
        except TypeError:
            old = _NON_WEAK_HOOK_UNSUBS.pop(id(bus), [])
        for unsub in old:
            try:
                unsub()
            except Exception:
                _log.debug("failed unregistering previous config hook", exc_info=True)
        if from_live_config:
            try:
                old_projects = _PROJECT_HOOK_UNSUBS.pop(bus, {})
            except TypeError:
                old_projects = _NON_WEAK_PROJECT_HOOK_UNSUBS.pop(id(bus), {})
            for _installed, unsubs in old_projects.values():
                stale_project_unsubs.extend(unsubs)
        count = _install_config_hooks_locked(bus=bus, hooks_config=hooks_config)
    for unsub in stale_project_unsubs:
        try:
            unsub()
        except Exception:
            _log.debug("failed unregistering previous project hook", exc_info=True)
    if from_live_config:
        count += install_registered_project_hooks(bus=bus)
    return count
