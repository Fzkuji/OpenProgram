"""Remove a session an outside agent kept, in the way the agent itself documents.

Claude Code, Codex and Antigravity's ``agy`` CLI keep a session as files that
OpenProgram moves to its trash (``models/usage/harnesses/manage.py``). For any
other agent there are two ways, tried in this order:

* ACP's ``session/delete``, where the agent offers it
  (``sessionCapabilities.delete``, agentclientprotocol.com/protocol/v1/session-delete);
* the agent's own command: ``gemini --delete-session <id>``, ``hermes sessions
  delete <id> --yes``, ``opencode session delete <id>``, ``grok sessions delete <id>``.

A session on another machine (``harnesses.machine``) goes the same ways there: ``session/delete``,
the agent's own command, or for Claude Code and Codex the session's files, which are
deleted at once. A machine that does not answer is asked again later; one that was
removed from OpenProgram is not reached any more, and the copy stays.

An agent with neither keeps its copy, and the hint of a private chat names it
(:func:`keeps_copy`). Whether an agent offers ``session/delete`` is known once
one of its servers has started; the answer is kept in OpenProgram's cache.
"""
from __future__ import annotations

import json
import logging
import re
import shlex
import subprocess
import threading
from pathlib import Path
from typing import Any, Callable, Optional

_log = logging.getLogger(__name__)

#: Agents, by the provider name of their harness, whose sessions are files OpenProgram moves to its trash and then removes.
BY_FILES = frozenset({"claude-code-harness", "codex-harness", "antigravity-harness"})
#: The arguments after the agent's program that remove one session.
_COMMANDS: dict[str, Callable[[str], list[str]]] = {
    "gemini-cli-harness": lambda session_id: ["--delete-session", session_id],
    "hermes-harness": lambda session_id: ["sessions", "delete", session_id, "--yes"],
    "opencode-harness": lambda session_id: ["session", "delete", session_id],
    "grok-harness": lambda session_id: ["sessions", "delete", session_id],
}
_COMMAND_SECONDS = 60.0
#: ACP's "resource not found": a client treats the session as deleted.
_NOT_FOUND = -32002
_lock = threading.Lock()


#: The files the agents of :data:`BY_FILES` keep by a session's id (``$1``), as ``models/usage/harnesses/manage.py``
#: finds them on this computer. A Codex subagent's thread names the thread it came from in its first line.
_FILES_THERE = {
    "claude-code-harness": r"""op_home=${CLAUDE_CONFIG_DIR:-$HOME/.claude}
rm -rf -- "$op_home"/projects/*/"$1".jsonl "$op_home"/projects/*/"$1" \
  "$op_home/file-history/$1" "$op_home/session-env/$1" "$op_home"/todos/"$1"-*.json""",
    "codex-harness": r"""op_home=${CODEX_HOME:-$HOME/.codex}
for op_top in sessions archived_sessions; do
  [ -d "$op_home/$op_top" ] || continue
  find "$op_home/$op_top" -type f -name "rollout-*$1*" -exec rm -f -- {} + || exit 1
  find "$op_home/$op_top" -type f -name "rollout-*.jsonl" -exec awk -v id="$1" '
    FNR == 1 && index($0, "\"parent_thread_id\"") && index($0, id) { print FILENAME }
    FNR > 1 { nextfile }' {} + | while IFS= read -r op_file; do rm -f -- "$op_file"; done
done""",
}
#: Ids that name files: nothing else reaches a command that deletes.
_FILE_ID = re.compile(r"[0-9A-Fa-f]{8}(?:-[0-9A-Fa-f]{4}){3}-[0-9A-Fa-f]{12}")


def _cache_file() -> Path:
    """``cache/session-delete.json``, made again when lost."""
    from openprogram.state.paths import get_state_dir
    return Path(get_state_dir()) / "cache" / "session-delete.json"


def _offers() -> dict[str, bool]:
    try:
        kept = json.loads(_cache_file().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return {str(name): bool(value) for name, value in kept.items()} if isinstance(kept, dict) else {}


def _kept_as(harness: str, machine_id: str) -> str:
    return f"{harness}@{machine_id}" if machine_id else harness


def note_capabilities(harness: str, answer: Any, *, machine_id: str = "") -> bool:
    """Whether an ACP agent's ``initialize`` answer offers ``session/delete``; kept for the
    one installed on this computer, or on the machine ``machine_id``."""
    capabilities = answer.get("agentCapabilities") if isinstance(answer, dict) else None
    sessions = capabilities.get("sessionCapabilities") if isinstance(capabilities, dict) else None
    offered = isinstance(sessions, dict) and sessions.get("delete") not in (None, False)
    harness = _kept_as(harness, machine_id)
    with _lock:
        kept = _offers()
        if kept.get(harness) is not offered:
            try:
                from openprogram.host._platform.filesystem import write_json_atomic
                _cache_file().parent.mkdir(parents=True, exist_ok=True)
                write_json_atomic(_cache_file(), {**kept, harness: offered})
            except OSError:
                _log.debug("session/delete of %s not kept", harness, exc_info=True)
    return offered


def keeps_copy(harness: str, machine_id: str = "") -> bool:
    """Whether what a private chat did in this agent stays in it after the chat ended."""
    if not machine_id and harness == "antigravity-harness":
        # A conversation made in the app is the app's; ``agy`` alone keeps files that can go.
        from openprogram.runtime.harnesses.antigravity import agy
        return agy.binary_path() is None
    if harness in BY_FILES or harness in _COMMANDS:
        return False
    return not _offers().get(_kept_as(harness, machine_id))


def has_command(harness: str) -> bool:
    """Whether the agent's own command removes one session."""
    return harness in _COMMANDS


def _acp_agent(harness: str) -> Optional[Any]:
    from openprogram.runtime.harnesses.acp import agents
    agents.sync()
    return agents.find(harness.removesuffix("-harness"))


def _start(harness: str, machine_id: str = "") -> Optional[Any]:
    """The agent's ACP server, started; None for one that has none or is not installed."""
    from openprogram.runtime.harnesses.codex.client import AppServerError
    if machine_id:
        from openprogram.host.machines import get_machine
        from openprogram.runtime.harnesses.acp import agents, client
        from openprogram.runtime.harnesses.machine import find
        machine, there = get_machine(machine_id), agents.on_machine(harness.removesuffix("-harness"))
        if machine is None or there is None or find(machine, there.id) is None:
            return None
        try:
            return client.start_acp_server(there, machine=machine)
        except AppServerError:
            if harness in _COMMANDS:
                return None     # its command needs no server
            raise
    if harness == "hermes-harness":
        from openprogram.runtime.harnesses.hermes import client
    elif harness == "gemini-cli-harness":
        from openprogram.runtime.harnesses.gemini_cli import client
    elif harness == "deepseek-harness":
        from openprogram.runtime.harnesses.deepseek import client
    else:
        from openprogram.runtime.harnesses.acp import client
        agent = _acp_agent(harness)
        if agent is None or client.binary_path(agent) is None:
            return None
        return client.start_acp_server(agent)
    try:
        return client.start_acp_server() if client.binary_path() else None
    except AppServerError:
        if harness in _COMMANDS:
            return None         # its command needs no server
        raise


def _by_protocol(harness: str, session_id: str, machine_id: str = "") -> Optional[bool]:
    """Whether ``session/delete`` removed it; None where the agent does not offer it."""
    if harness == "cursor-harness" or harness in BY_FILES or not machine_id and _offers().get(harness) is False:
        return None
    from openprogram.runtime.harnesses.codex.client import AppServerError
    server = _start(harness, machine_id)
    if server is None:
        return None
    try:
        if not server.deletes_sessions:
            return None
        server.request("session/delete", {"sessionId": session_id}, timeout=_COMMAND_SECONDS)
        return True
    except AppServerError as exc:
        if exc.code == _NOT_FOUND:
            return True
        _log.info("%s did not delete a session (%s)", harness, exc)
        return False
    finally:
        server.kill()


def _program(harness: str) -> Optional[str]:
    if harness == "hermes-harness":
        from openprogram.runtime.harnesses.hermes.client import binary_path
        return binary_path()
    if harness == "gemini-cli-harness":
        from openprogram.runtime.harnesses.gemini_cli.client import binary_path
        return binary_path()
    from openprogram.runtime.harnesses.acp import client
    agent = _acp_agent(harness)
    return client.binary_path(agent) if agent is not None else None


def _by_command(harness: str, session_id: str, cwd: Optional[str]) -> Optional[bool]:
    """Whether the agent's own command removed it; None for an agent without one."""
    arguments = _COMMANDS.get(harness)
    binary = _program(harness) if arguments is not None else None
    if arguments is None or binary is None:
        return None
    if session_id.startswith("-"):
        return None             # it would be read as an option
    from openprogram.host._platform.process_ownership import run_with_deadline
    from openprogram.runtime.harnesses import launch
    argv = launch.start_argv([*launch.command(binary), *arguments(session_id)])
    # Gemini CLI looks for the session among those of the folder it is started in.
    folder = cwd if cwd and Path(cwd).is_dir() else None
    done = run_with_deadline(argv, timeout=_COMMAND_SECONDS, cwd=folder, text=True, errors="replace")
    if done.returncode == 0:
        return True
    said = f"{done.stdout or ''}\n{done.stderr or ''}".lower()
    if "not found" in said or "no session" in said:
        return True
    _log.info("%s ended with %s while deleting a session", harness, done.returncode)
    return False


def _on_machine(machine: Any, harness: str, session_id: str, cwd: Optional[str]) -> Optional[bool]:
    """:func:`_by_command`, or the session's files, on ``machine``. ``ConnectionError`` when it does not answer."""
    from openprogram.host.machines.remote import RemoteFS
    from openprogram.runtime.harnesses import machine as machines
    words: list[str] = []
    if harness in _FILES_THERE:
        if not _FILE_ID.fullmatch(session_id):
            return None
        script = f"set -- {session_id}\n{_FILES_THERE[harness]}"
    elif harness in _COMMANDS and not session_id.startswith("-"):
        found = machines.find(machine, harness.removesuffix("-harness"))
        if found is None:
            return None
        words = [found[0], *_COMMANDS[harness](session_id)]
        path = f"{found[0].rsplit('/', 1)[0]}:{machines.tools(machine).path}"
        script = (f"cd -- {shlex.quote(cwd)} 2>/dev/null\n" if cwd else "") + f"PATH={shlex.quote(path)} {shlex.join(words)}"
    else:
        return None
    # A login shell, as the agent ran in: its profile can move the agent's folder.
    quoted = shlex.quote(script)
    code, out, err = RemoteFS(machine).run(
        f"if command -v bash >/dev/null 2>&1; then exec bash -lc {quoted}; fi\nexec sh -lc {quoted}",
        None, _COMMAND_SECONDS)
    if code == 0:
        return True
    said = (out + b"\n" + err).decode("utf-8", "replace").lower()
    if words and ("not found" in said or "no session" in said):
        return True
    _log.info("%s ended with %s while deleting a session on %s", harness, code, machine.id)
    return False


def remove(harness: str, session_id: str, cwd: Optional[str] = None, machine_id: str = "") -> bool:
    """Whether nothing is left to do: the session is gone, or the agent has no way to remove it."""
    from openprogram.runtime.harnesses.codex.client import AppServerError
    try:
        if machine_id:
            from openprogram.host.machines import get_machine
            machine = get_machine(machine_id)
            if machine is None:
                return True
            done = _by_protocol(harness, session_id, machine_id)
            if done is None:
                done = _on_machine(machine, harness, session_id, cwd)
        else:
            done = _by_protocol(harness, session_id)
            if done is None:
                done = _by_command(harness, session_id, cwd)
    except (AppServerError, OSError, RuntimeError, subprocess.SubprocessError, ValueError):
        _log.warning("a session of %s was not removed", harness, exc_info=True)
        return False
    return done is not False


__all__ = ["BY_FILES", "has_command", "keeps_copy", "note_capabilities", "remove"]
