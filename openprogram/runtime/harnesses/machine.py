"""An outside agent that runs where the conversation's folder is: on an SSH host or in a WSL distribution.

A project's folder can be on another machine (``host.machines``). An agent that
runs a conversation there has to be a program of that machine: the one on this
computer cannot open the folder. This module finds the agents installed there
(:func:`tools`), builds the program one runs as (:func:`program`; how its
streams come here is ``host.backend.program``), and says how a missing one is
installed (:func:`setup`).

It is the machine's own agent: its version, its settings, its sign-in and its
saved sessions are those the person has there. OpenProgram copies no
credential to an SSH host. A WSL distribution is this computer, and its agent
gets the key of Model Services as the one on Windows does.

OpenProgram's models reach an agent through the gateway, which listens on this
computer. A distribution reaches it at the address ``models/gateway/agents``
finds for it (:func:`gateway_address`). An SSH host does not: nothing of this
computer is opened to it, so an agent there runs on its own models only.

Which folders a program is looked for in: the ``PATH`` of the account's
interactive shell, where Node version managers put themselves, and the
folders installers use. In a distribution, folders on Windows' drives are left
out unless the home folder is on one: WSL appends Windows' ``PATH``, and a
Windows program found there is not the distribution's.
"""
from __future__ import annotations

import hashlib
import logging
import shlex
import threading
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Iterable, Mapping, Optional

from openprogram.host._platform.language import Both, chinese_of
from openprogram.runtime.harnesses import failure

if TYPE_CHECKING:
    from openprogram.host.backend.program import Program
    from openprogram.host.machines import Machine

_log = logging.getLogger(__name__)

#: The connection methods an agent runs through.
METHODS = ("ssh", "wsl")
#: The agents that run there, by harness id, with the program each is; the ACP agents are in ``acp.agents``.
_PROGRAMS = {"claude-code": "claude", "codex": "codex", "gemini-cli": "gemini", "hermes": "hermes"}
#: How long what was found on a machine is used without looking again.
FRESH_SECONDS = 300.0
#: How soon a machine is searched again for a program that was not there.
MISSING_SECONDS = 5.0
#: The longest a search may take; a stopped distribution starts first.
SEARCH_SECONDS = 90.0


class MachineAgentError(RuntimeError):
    """An agent cannot run on the machine; the text is for the person. ``code`` and ``machine`` say the
    reason to a client that words it itself: those of ``MachineError``, or ``no_agents``."""

    def __init__(self, message: str, *, code: str = "", machine: str = "", zh: str = "") -> None:
        super().__init__(message)
        self.zh = zh
        self.code = code
        self.machine = machine


def _refused(exc: Exception) -> MachineAgentError:
    return MachineAgentError(str(exc), code=getattr(exc, "code", ""), machine=getattr(exc, "machine", ""), zh=chinese_of(exc))


def of_session(session_id: Optional[str]) -> Optional["Machine"]:
    """The machine the conversation's agent runs on, or None for this computer.

    :class:`MachineAgentError` for a machine that was removed or switched off, and for one
    reached in a way that carries no program's streams.
    """
    from openprogram.host.machines import MachineError, resolve_for_session
    try:
        machine = resolve_for_session(session_id)
    except MachineError as exc:
        raise _refused(exc) from exc
    return on(machine)


def on(machine: Optional["Machine"]) -> Optional["Machine"]:
    """``machine`` where an agent has to run there, None where it runs on this computer."""
    if machine is None or not machine.remote_files:
        return None
    if machine.method not in METHODS:
        raise MachineAgentError(
            f"Third-party agents run on this computer, on SSH hosts and in WSL distributions, not on {machine.name}. "
            "Choose OpenProgram in the Harness menu.", code="no_agents", machine=machine.name,
            zh=f"第三方 Agent 在这台电脑、SSH 主机和 WSL 发行版上运行，不能在 {machine.name} 上运行。请在 Harness 菜单里选择 OpenProgram。")
    return machine


def asked_about(*, session_id: str = "", project_id: str = "", machine_id: str = "") -> Optional["Machine"]:
    """The machine a question about agents is about: one named, a project's (a new conversation is
    not in the store yet, its project is chosen), or a conversation's."""
    from openprogram.host.machines import MachineError, get_machine, resolve_for_project
    if machine_id:
        machine = get_machine(machine_id)
        if machine is None:
            raise MachineAgentError(f"There is no machine {machine_id!r}.", zh=f"没有机器 {machine_id!r}。")
        if not machine.enabled:
            raise MachineAgentError(f"{machine.name} is switched off.", code="switched_off", machine=machine.name,
                                    zh=f"{machine.name} 已关闭。")
        return on(machine)
    if project_id:
        from openprogram.state.store.project.project_store import get_project
        project = get_project(project_id)
        if project is not None:
            try:
                return on(resolve_for_project(project))
            except MachineError as exc:
                raise _refused(exc) from exc
    return of_session(session_id) if session_id else None


def of_turn(req: Any, provider: str, model: Optional[str] = None) -> Optional["Machine"]:
    """:func:`of_session` for a turn: what is wrong with the machine is the turn's error."""
    session_id = req.get("session_id") if isinstance(req, Mapping) else getattr(req, "session_id", None)
    try:
        return of_session(session_id)
    except MachineAgentError as exc:
        from openprogram.models.providers.failures.errors import ErrorReason, LLMError
        raise LLMError(message=str(exc), reason=ErrorReason.INVALID_REQUEST, provider=provider, model=model, zh=exc.zh) from exc


def id_of(machine: Optional["Machine"]) -> str:
    """The id a thread record and a kept reading name the machine by; "" is this computer."""
    return machine.id if machine is not None else ""


def kept_as(harness_id: str, machine: Optional["Machine"]) -> str:
    """The name what is known of an agent on ``machine`` is kept under."""
    return f"{harness_id}@{machine.id}" if machine is not None else harness_id


def connection_mark(machine: "Machine") -> str:
    """Changes when the machine is reached another way: what was read before is of another computer."""
    from openprogram.host.machines import remote
    return remote.connection_mark(machine)


# -- what is installed there --------------------------------------------------

@dataclass(frozen=True)
class Tools:
    """What a machine has for running agents."""

    home: str = ""
    system: str = ""                                          # ``uname -s``: Linux, Darwin
    path: str = ""                                            # the interactive shell's PATH
    programs: dict[str, tuple[str, str]] = field(default_factory=dict)  # name -> (absolute path, version)


#: ``$1`` is 1 in a WSL distribution; the names of the programs follow, ``-`` before one that is not asked its version.
#: KILL, since an interactive bash ignores TERM: one whose profile waits for something would never end.
_SEARCH = r"""in_wsl=$1; shift
limit() { op_n=$1; shift; if command -v timeout >/dev/null 2>&1; then timeout -s KILL "$op_n" "$@"; else "$@"; fi; }
op_shell=${SHELL:-}
[ -x "$op_shell" ] || op_shell=$(getent passwd "$(id -un)" 2>/dev/null | cut -d: -f7)
[ -x "$op_shell" ] || op_shell=sh
op_path=$(limit 15 "$op_shell" -lic 'printf "\nopenprogram-path:%s\n" "$PATH"' </dev/null 2>/dev/null |
  sed -n 's/^openprogram-path://p' | tail -n 1)
op_path=${op_path:-$PATH}
op_more=$op_path:$HOME/.local/bin:$HOME/.claude/local:$HOME/.bun/bin:$HOME/.npm-global/bin:$HOME/.volta/bin
op_more=$op_more:$HOME/.opencode/bin:$HOME/.cargo/bin:/usr/local/bin:/opt/homebrew/bin:/home/linuxbrew/.linuxbrew/bin
for op_d in "$HOME"/.nvm/versions/node/*/bin; do [ -d "$op_d" ] && op_more=$op_more:$op_d; done
op_drives=
[ "$in_wsl" = 1 ] && op_drives=$(awk '$1 ~ /^[A-Za-z]:/ {print $2}' /proc/mounts 2>/dev/null)
of_windows() {
  [ "$in_wsl" = 1 ] || return 1
  case "$1/" in "$HOME"/*) return 1;; esac
  case "$1/" in /mnt/[A-Za-z]/*) return 0;; esac
  for op_m in $op_drives; do case "$1/" in "$op_m"/*) return 0;; esac; done
  return 1
}
printf 'home:%s\nsystem:%s\npath:%s\n' "$HOME" "$(uname -s 2>/dev/null)" "$op_path"
for op_name in "$@"; do
  op_ask=1; case "$op_name" in -*) op_ask=; op_name=${op_name#-};; esac
  op_ifs=$IFS; IFS=:; op_found=
  case "$op_name" in
    /*) [ -f "$op_name" ] && [ -x "$op_name" ] && op_found=$op_name;;
    *) for op_d in $op_more; do
         IFS=$op_ifs
         if [ -n "$op_d" ] && [ -f "$op_d/$op_name" ] && [ -x "$op_d/$op_name" ] && ! of_windows "$op_d"; then
           op_found=$op_d/$op_name; break
         fi
       done;;
  esac
  IFS=$op_ifs
  [ -n "$op_found" ] || continue
  op_v=
  [ -z "$op_ask" ] || op_v=$(PATH="${op_found%/*}:$op_more" limit 15 "$op_found" --version </dev/null 2>/dev/null | head -n 1)
  printf 'program:%s\t%s\t%s\n' "$op_name" "$op_found" "$op_v"
done"""


def _acp_agents() -> list:
    from openprogram.runtime.harnesses.acp import agents
    return [*agents.BUILT_IN.values(), *agents.custom_agents().values()]


def _names() -> list[str]:
    """The programs looked for, ``-`` before one whose ``--version`` nothing is known of."""
    names = list(_PROGRAMS.values())
    for agent in _acp_agents():
        name = agent.command
        # A path of this computer names nothing there.
        if name.startswith("/") or not any(mark in name for mark in "/\\:"):
            names.append(name if agent.has_version else f"-{name}")
    return list(dict.fromkeys(names))


def parse(text: str) -> Tools:
    """What :data:`_SEARCH` printed."""
    said = {"home": "", "system": "", "path": ""}
    programs: dict[str, tuple[str, str]] = {}
    for line in text.splitlines():
        key, _, value = line.partition(":")
        if key in said:
            said[key] = value.strip()
        elif key == "program":
            name, _, rest = value.partition("\t")
            path, _, version = rest.partition("\t")
            if path.startswith("/"):
                programs[name] = (path, _version(version))
    if not said["home"].startswith("/"):
        raise ConnectionError(Both("the machine did not say its home folder", "机器没有返回它的主文件夹"))
    return Tools(said["home"].rstrip("/") or "/", said["system"], said["path"], programs)


def _version(line: str) -> str:
    import re
    match = re.search(r"\d+\.\d+(?:\.\d+)?[-.\w]*", line)
    return match.group(0) if match else ""


_tools: dict[str, tuple[float, str, Tools]] = {}
_locks: dict[str, threading.Lock] = {}
_state_lock = threading.Lock()


def tools(machine: "Machine", *, older: float = FRESH_SECONDS) -> Tools:
    """What is installed on ``machine``, searched again when it was last looked at more than
    ``older`` seconds ago. ``ConnectionError`` when the machine cannot be reached."""
    from openprogram.host.machines.remote import RemoteFS
    mark = connection_mark(machine)
    with _state_lock:
        lock = _locks.setdefault(machine.id, threading.Lock())
    asked = time.monotonic()
    with lock:
        with _state_lock:
            kept = _tools.get(machine.id)
        if kept is not None and kept[1] == mark and (kept[0] >= asked or time.monotonic() - kept[0] < older):
            return kept[2]
        words = shlex.join(["1" if machine.method == "wsl" else "0", *_names()])
        code, out, err = RemoteFS(machine).run(f"set -- {words}\n{_SEARCH}", None, SEARCH_SECONDS)
        if code and not out:
            raise ConnectionError(err.decode("utf-8", "replace").strip()
                                  or Both(f"the search ended with exit code {code}", f"搜索以退出码 {code} 结束"))
        found = parse(out.decode("utf-8", "replace"))
        with _state_lock:
            _tools[machine.id] = (time.monotonic(), mark, found)
        return found


def last_seen(machine: "Machine") -> Optional[Tools]:
    """What :func:`tools` last found, without asking the machine; None before the first search."""
    with _state_lock:
        kept = _tools.get(machine.id)
    return kept[2] if kept is not None and kept[1] == connection_mark(machine) else None


def listed_there(machine: "Machine", harness_id: str) -> bool:
    """Whether to offer the agent for work on ``machine``: it was found there, or nobody looked yet."""
    name, seen = _program_of(harness_id), last_seen(machine)
    return name is not None and (seen is None or name in seen.programs)


def forget() -> None:
    """Look again at the next question: an agent was added, or a test begins."""
    with _state_lock:
        _tools.clear()


def _program_of(harness_id: str) -> Optional[str]:
    """The program ``harness_id`` is on a machine; None for an agent that runs on this computer only."""
    if harness_id in _PROGRAMS:
        return _PROGRAMS[harness_id]
    from openprogram.runtime.harnesses.acp import agents
    agent = agents.find(harness_id)
    return agent.command if agent is not None else None


def runs_there(harness_id: str) -> bool:
    """Whether the agent can run on a machine at all. DeepSeek Harness and Antigravity are apps on
    this computer; ``cursor-agent`` is replaced by Grok Build."""
    return _program_of(harness_id) is not None


def find(machine: "Machine", harness_id: str, *, older: float = FRESH_SECONDS) -> Optional[tuple[str, str]]:
    """``(path, version)`` of the agent on ``machine``, or None. ``ConnectionError`` as :func:`tools`."""
    name = _program_of(harness_id)
    if name is None:
        return None
    found = tools(machine, older=older).programs.get(name)
    if found is None and older > MISSING_SECONDS:
        found = tools(machine, older=MISSING_SECONDS).programs.get(name)  # installed since
    return found


def binary(machine: "Machine", harness_id: str, label: str) -> str:
    """The agent's program on ``machine``. :class:`MachineAgentError` says why there is none."""
    if not runs_there(harness_id):
        raise MachineAgentError(**failure.runs_here_only(label, machine))
    try:
        found = find(machine, harness_id)
    except ConnectionError as exc:
        raise MachineAgentError(str(exc)) from exc
    if found is None:
        raise MachineAgentError(**failure.not_installed(label, harness_id, machine))
    return found[0]


# -- how to install and sign in -----------------------------------------------

#: How each agent is installed on Linux and macOS: a command, or "" where its page lists several; its page;
#: and what signs in, with what to enter once it runs.
_SETUP: dict[str, tuple[str, str, str, str]] = {
    "claude-code": ("curl -fsSL https://claude.ai/install.sh | bash", "https://code.claude.com/docs/en/setup",
                    "claude auth login", ""),
    "codex": ("npm install -g @openai/codex", "https://developers.openai.com/codex/cli", "codex login", ""),
    "gemini-cli": ("npm install -g @google/gemini-cli", "https://github.com/google-gemini/gemini-cli", "gemini", ""),
    "hermes": ("", "https://github.com/NousResearch/hermes-agent", "hermes setup", ""),
    "grok": ("curl -fsSL https://x.ai/cli/unified/install.sh | bash", "https://x.ai/cli", "grok login", ""),
    "opencode": ("curl -fsSL https://opencode.ai/install | bash", "https://opencode.ai", "", ""),
    "pi": ("npm install -g pi-acp", "https://github.com/svkozak/pi-acp", "", ""),
    "goose": ("", "https://goose-docs.ai", "", ""),
    "copilot": ("npm install -g @github/copilot", "https://docs.github.com/copilot/how-tos/copilot-cli", "", ""),
    "antigravity": ("curl -fsSL https://antigravity.google/cli/install.sh | bash", "https://antigravity.google", "agy", ""),
    "cursor": ("", "", "cursor-agent login", ""),
}
#: The command for Windows where the one above needs a POSIX shell; "" where the agent's page says how.
_WINDOWS_INSTALL = {"claude-code": "irm https://claude.ai/install.ps1 | iex", "opencode": "",
                    "antigravity": "", "grok": "irm https://x.ai/cli/unified/install.ps1 | iex"}


def setup_here(harness_id: str) -> Optional[dict[str, str]]:
    """:func:`setup` for an agent on this computer, whose ``machine`` and ``connect`` are ""; None
    where nothing is known of installing or signing in to it."""
    import sys
    install, url, sign_in, then = _SETUP.get(harness_id, ("", "", "", ""))
    if sys.platform == "win32":
        install = _WINDOWS_INSTALL.get(harness_id, install)
    if not sign_in:
        from openprogram.runtime.harnesses.acp import agents
        agent = agents.BUILT_IN.get(harness_id)
        if agent is not None:
            sign_in, then = agent.sign_in_command, agent.sign_in_then
    if not (install or url or sign_in):
        return None
    return {"machine": "", "connect": "", "install": install, "url": url, "signIn": sign_in, "then": then}


def setup(machine: "Machine", harness_id: str) -> dict[str, str]:
    """What the person does on ``machine`` for an agent that is missing or signed out: ``connect``
    opens a shell there, ``install`` and ``signIn`` are run in it, ``url`` is the agent's page."""
    install, url, sign_in, then = _SETUP.get(harness_id, ("", "", "", ""))
    if not sign_in:
        from openprogram.runtime.harnesses.acp import agents
        agent = agents.find(harness_id)
        if agent is not None:
            sign_in, then = agent.sign_in_command, agent.sign_in_then
    if harness_id == "codex" and machine.method == "ssh":
        # Its usual sign-in answers on 127.0.0.1 of the machine, which this computer's browser does not reach.
        sign_in = "codex login --device-auth"
    connection = machine.connection
    where = str(connection.get("distro" if machine.method == "wsl" else "target")) if connection is not None else ""
    connect = f"wsl -d {where}" if machine.method == "wsl" else f"ssh {shlex.quote(where)}"
    return {"machine": machine.name, "connect": connect, "install": install, "url": url, "signIn": sign_in, "then": then}


# -- the program ----------------------------------------------------------------

def _chat(key: str) -> str:
    """The mark of a conversation's programs: another OpenProgram folder's are other programs."""
    from openprogram.state.paths import get_state_dir
    return hashlib.sha256(f"{get_state_dir()}\0{key}".encode("utf-8")).hexdigest()[:20]


def program(machine: "Machine", argv: list[str], *, cwd: str, env: Optional[Mapping[str, str]] = None,
            files: Optional[Mapping[str, str]] = None, direct: Iterable[str] = (), chat: str = "") -> "Program":
    """``argv``, the agent's program on ``machine`` and its arguments, ready to start in ``cwd``.
    ``chat`` names the conversation it runs for (its process pool's key)."""
    from openprogram.host.backend import backend_for
    from openprogram.host.backend.program import Program
    known = tools(machine)
    folder = argv[0].rsplit("/", 1)[0] or "/"
    path = [folder, *(part for part in known.path.split(":") if part and part != folder)]
    return Program(backend_for(machine), list(argv), cwd, dict(env or {}), ":".join(path), dict(files or {}),
                   tuple(direct), _chat(chat or f"listing {argv[0]}"))


# -- the gateway ----------------------------------------------------------------

def reaches_gateway(machine: Optional["Machine"]) -> bool:
    """Whether OpenProgram's own models can be offered in an agent there."""
    return machine is None or machine.method == "wsl"


_reached: dict[tuple[str, str], float] = {}


def gateway_address(machine: "Machine", url: str) -> str:
    """``url``, an address of the gateway on this computer, as an agent on ``machine`` reaches it.
    :class:`MachineAgentError` where it does not."""
    if not reaches_gateway(machine):
        raise MachineAgentError(
            f"{machine.name} does not reach OpenProgram on this computer, so an agent there runs on its own models "
            "only. Choose one of them in the model menu.",
            zh=f"{machine.name} 连接不到这台电脑上的 OpenProgram，那里的 Agent 只能使用它自己的模型。请在模型菜单里选择其中一个。")
    from openprogram.models.gateway.agents import wsl, wsl_net
    name = str(machine.connection.get("distro"))
    distro = wsl.look(name)
    if distro is None:
        raise MachineAgentError(f"The distribution {name} did not answer.", zh=f"发行版 {name} 没有响应。")
    there = distro.base(url)
    if time.monotonic() - _reached.get((name, there), float("-inf")) < wsl_net.REACH_AGE:
        return there
    ok, told = wsl.reach(name, there)
    if told and not ok and there != url and distro.net.lower() != "bridged":
        # A firewall keeps WSL off this address; the search ends with one that answers, where there is one.
        wsl_net.find_via(name, distro.gateway, there, wsl.reach)
        there = distro.base(url)
        ok, told = wsl.reach(name, there)
    if told and not ok:
        raise MachineAgentError(
            wsl_net.unreachable_detail("The agent", name, there),
            zh=f"Agent 通过 {there} 连接 OpenProgram，但从 WSL {name} 访问这个地址没有响应：Windows 防火墙阻止了 WSL。"
               "请在 Windows 询问时允许 OpenProgram，或在管理员 PowerShell 中运行："
               f"{wsl_net.firewall_command()}。在 Windows 11 上，也可以在 %UserProfile%\\.wslconfig 的 [wsl2] 下设置 "
               "networkingMode=mirrored，让 WSL 通过 127.0.0.1 连接 OpenProgram。")
    _reached[(name, there)] = time.monotonic()
    return there


def host_of(url: str) -> str:
    from urllib.parse import urlsplit
    return urlsplit(url).hostname or ""


# -- the message ------------------------------------------------------------------

#: The largest attached file copied to an SSH host.
COPY_BYTES = 32 * 1024 * 1024


def message_text(req: Any, machine: Optional["Machine"], *, strip_images: bool = False,
                 text: Optional[str] = None) -> str:
    """The person's words with each attached file named by the path the agent opens it at. ``text``
    is a message sent while the turn of ``req`` runs, in place of the one that began it."""
    from openprogram.state.messages.attachment_markers import format_for_outside
    text = (getattr(req, "user_text", None) if text is None else text) or ""
    if machine is None:
        return format_for_outside(text, strip_images=strip_images)
    from openprogram.runtime.context.session_database import default_db
    from openprogram.runtime.conversation.session_settings.workdir import remote_project_folder
    session_id = str(getattr(req, "session_id", "") or "")
    folder = (remote_project_folder(session_id) or "").rstrip("/")
    private = private_files(session_id) if (default_db().get_session(session_id) or {}).get("private") else ""

    def path_of(path: str) -> str:
        # Inside the project's folder the path is the machine's, though a file here may have the same one.
        return path if folder and path.startswith(f"{folder}/") else path_there(machine, path, private)

    return format_for_outside(text, strip_images=strip_images, path_of=path_of)


#: Where the files attached to a message are copied to, below the home folder of an SSH host.
_COPIES = ".cache/openprogram/attachments"


#: How long a copy stays after it was last attached to a message. Attached again, it is copied again.
_COPY_DAYS = 30
_TIDY_SECONDS = 24 * 3600.0
_tidied: dict[str, float] = {}


def _remove_old_copies(machine: "Machine") -> None:
    """Delete the copies nobody attached for :data:`_COPY_DAYS`, at most once a day for a machine. Those of
    a private conversation go with it."""
    from openprogram.host.machines.remote import RemoteFS
    now = time.monotonic()
    if now - _tidied.get(machine.id, float("-inf")) < _TIDY_SECONDS:
        return
    _tidied[machine.id] = now
    code, _out, err = RemoteFS(machine).run(
        f'cd "$HOME/{_COPIES}" || exit 1\n'
        f"find . -type f ! -path './private-*' -mtime +{_COPY_DAYS} -exec rm -f -- {{}} +\n"
        'for op_d in [!p]*/; do rmdir -- "$op_d" 2>/dev/null; done; :', None, 60)
    if code:
        _log.info("old copies on %s were not removed: %s", machine.id, err.decode("utf-8", "replace").strip())


def private_files(session_id: str) -> str:
    """The folder in :data:`_COPIES` of a private conversation, which is deleted with it."""
    return f"private-{_chat(session_id)}"


def remove_private_files(machine: "Machine", folder: str) -> None:
    """Delete what :func:`path_there` copied for a private conversation. ``ConnectionError`` when the
    machine does not answer."""
    from openprogram.host.machines.remote import RemoteFS
    if not folder.startswith("private-") or not folder.removeprefix("private-").isalnum():
        raise ValueError(f"{folder!r} is not a private conversation's folder")
    code, _out, err = RemoteFS(machine).run(f'rm -rf -- "$HOME/{_COPIES}/{folder}"', None, 60)
    if code:
        raise OSError(err.decode("utf-8", "replace").strip() or f"exit code {code}")


def path_there(machine: "Machine", path: str, folder: str = "") -> str:
    """How ``machine`` names the file ``path``. A distribution mounts this computer's drives; an SSH
    host gets a copy in ``~/.cache/openprogram/attachments``, in its ``folder`` when one is named. A path
    that is no file here is the machine's own (an ``@`` mention of a file in the project)."""
    import os
    if machine.method == "wsl":
        from openprogram.host.machines.remote import own_path
        return own_path(machine, path)
    if not os.path.isfile(path):
        return path
    from openprogram.host.machines.remote import RemoteFS
    try:
        if os.path.getsize(path) > COPY_BYTES:
            return f"{path} (on the person's computer, too large to copy here)"
        with open(path, "rb") as handle:
            data = handle.read()
        name = "".join("_" if char in '/\\\0:\n' else char for char in os.path.basename(path)) or "file"
        copies = "/".join(part for part in (tools(machine).home.rstrip("/"), _COPIES, folder) if part)
        there = f"{copies}/{hashlib.sha256(data).hexdigest()[:16]}/{name}"
        fs = RemoteFS(machine)
        # Used again, a copy counts as new.
        if fs.run(f"[ -f {shlex.quote(there)} ] && touch -- {shlex.quote(there)}", None, 60)[0]:
            fs.write_bytes(there, data)
            _remove_old_copies(machine)
        return there
    except OSError as exc:  # ConnectionError is one
        _log.info("attached file not copied to %s: %s", machine.id, exc)
        return f"{path} (on the person's computer, not copied here)"


__all__ = [
    "METHODS", "MachineAgentError", "Tools", "asked_about", "binary", "connection_mark", "find", "forget", "gateway_address", "host_of",
    "id_of", "kept_as", "last_seen", "listed_there", "message_text", "of_session", "of_turn", "on", "parse", "path_there", "private_files", "program", "reaches_gateway", "remove_private_files",
    "runs_there", "setup", "setup_here", "tools",
]
