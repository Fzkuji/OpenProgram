"""An agent's ACP server on stdio: one process per conversation, and the models it offered.

The line protocol (JSON-RPC 2.0, newline-delimited) and the process pool are those of the
other harnesses (``deepseek.client.AcpServer``, ``codex.client.ProcessPool``). What an agent
can do is read from its ``initialize`` answer, never assumed from its name:

* a saved session reopens with ``session/resume`` where ``sessionCapabilities.resume`` is
  offered, else with ``session/load`` where ``loadSession`` is, else not at all;
* a session's model and thinking level are its config options of the categories ``model``
  and ``thought_level`` (``session/set_config_option``); an agent without them that answers
  with ``models`` takes ``session/set_model``.

An agent signs in by itself. ``authenticate`` is called only for a sign-in the agent's own
documentation asks a client to choose and that needs no browser (``AcpAgent.auth_methods``);
``auth_required`` from any other tells the person which command signs in. No credential is read.
Whether it is signed in is what the agent last said: its ``auth/status`` answer where it offers
one, a session it started, or one it refused.

:func:`check` asks an agent the person just picked, before their first message. It reads the
models from a session of its own only where that session can be deleted again (``session/delete``,
or the agent's own command, ``session_removal.py``), so nothing is left in the person's history. Any other agent is listed with its
default until a conversation has seen its models. Both are kept in OpenProgram's cache, and the
listing itself starts no process.
"""
from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
from pathlib import Path
from typing import Any, Optional

from openprogram.host._platform.language import chinese_of
from openprogram.runtime.harnesses.acp import agents
from openprogram.runtime.harnesses.acp.agents import AcpAgent
from openprogram.runtime.harnesses.codex.client import REQUEST_TIMEOUT_SECONDS, AppServerError, ProcessPool
from openprogram.runtime.harnesses.deepseek.client import AUTH_REQUIRED, AcpServer
from openprogram.runtime.harnesses.failure import REMOVED, not_installed, not_started, signed_out
from openprogram.runtime.harnesses.machine import kept_as

_log = logging.getLogger(__name__)

#: How long a lookup that found no program is kept.
_MISSING_SECONDS = 300.0
#: Option ids that name a thinking level, for an agent that gives its options no category.
_EFFORT_IDS = frozenset({"reasoning_effort", "effort", "thought_level", "thinking", "thinking_level"})


# -- the program ------------------------------------------------------------

_found: dict[str, tuple[Optional[str], float]] = {}


_COMMIT = re.compile(r"^[0-9a-f]{10,40}$")


def editor_launcher(binary: str) -> bool:
    """Whether ``binary`` is a launcher an editor ships beside itself, told by
    the ``product.json`` an editor's install keeps (after yetone/magpie
    ``internal/agent/copilot_byok.go`` ``editorLauncher``, MIT License)."""
    folder = Path(os.path.realpath(binary)).parent
    for _ in range(3):
        if (folder / "product.json").is_file() or (folder / "resources" / "app" / "product.json").is_file():
            return True
        try:
            for entry in folder.iterdir():
                if entry.is_dir() and _COMMIT.match(entry.name) and \
                        (entry / "resources" / "app" / "product.json").is_file():
                    return True
        except OSError:
            pass
        if folder.parent == folder:
            break
        folder = folder.parent
    return False


def binary_path(agent: AcpAgent) -> Optional[str]:
    """The agent's program: ``<ID>_ACP_BINARY``, a full path the person entered, else its
    command on PATH or where their terminal finds it."""
    configured = os.environ.get(agents.binary_variable(agent))
    if configured:
        return configured if Path(configured).is_file() else None
    entered = os.path.expanduser(agent.command)
    if os.path.isabs(entered):
        import shutil
        return shutil.which(entered)
    from openprogram.runtime.harnesses.claude_code.client import login_path_unchanged_since, which_in_login_shell
    path, at = _found.get(agent.id, (None, 0.0))
    if login_path_unchanged_since(at):
        if path and Path(path).is_file():
            return path
        if agent.id in _found and path is None and time.monotonic() - at < _MISSING_SECONDS:
            return None
    looked = time.monotonic()
    refused = None
    if agent.id == "copilot":
        # VS Code puts a ``copilot`` launcher of its own on PATH, which only offers an install.
        refused = editor_launcher
    path = agents.on_path(agent.command, os.environ.get("PATH", "").split(os.pathsep), refused)
    if path is None:
        path = which_in_login_shell(agent.command)
        if path and refused is not None and refused(path):
            path = None
    _found[agent.id] = (path, looked)
    return path


def _path_env(binary: str) -> dict[str, str]:
    """A PATH with the program's folder and Node's: a npm launcher runs ``node``, and Pi's
    adapter runs the ``pi`` beside it."""
    from openprogram.runtime.harnesses.claude_code.client import node_path_env
    current = node_path_env().get("PATH") or os.environ.get("PATH", "")
    folder = str(Path(binary).parent)
    if folder not in current.split(os.pathsep):
        current = os.pathsep.join([folder, current]) if current else folder
    return {"PATH": current} if current != os.environ.get("PATH", "") else {}


def binary_version(agent: AcpAgent, binary: str) -> str:
    """What the program prints for ``--version``, asked at each reading of the agent; an agent the person
    added is not asked, as nothing says what its command does with that argument."""
    if not agent.has_version:
        return ""
    from openprogram.runtime.harnesses.hermes.client import binary_version as version_of
    return version_of(binary)


# -- the ACP server ---------------------------------------------------------

class AcpAgentServer(AcpServer):
    """One agent's ACP server process."""

    def __init__(self, agent: AcpAgent, argv: list[str], *, env: Optional[dict[str, str]] = None,
                 program: Any = None, machine: Any = None) -> None:
        super().__init__(argv, env=env, program=program)
        self.agent = agent
        self.machine = machine
        #: What is known of the agent is kept under this name: one on another machine is another install.
        self.kept_as = kept_as(agent.id, machine)
        self.label = agent.label
        self.provider = agent.provider
        self.thread_name = f"{agent.id}-acp"
        self.capabilities: dict = {}
        self.methods: list[dict] = []

    #: Its command can be run again in a terminal for a sign-in of the kind ``terminal``.
    client_capabilities = {"auth": {"terminal": True}}

    def _initialized(self, answer: dict) -> None:
        offered = answer.get("agentCapabilities")
        self.capabilities = offered if isinstance(offered, dict) else {}
        self.methods = [m for m in answer.get("authMethods") or [] if isinstance(m, dict)]
        methods = {str(m.get("id")) for m in self.methods}
        for method, variable in self.agent.auth_methods:
            here = os.environ if self.machine is None else {}
            if method in methods and (not variable or here.get(variable) or self.env.get(variable)):
                try:
                    self.request("authenticate", {"methodId": method, "_meta": {"headless": True}}, timeout=60)
                except AppServerError as exc:
                    if exc.exited:
                        raise
                    _log.info("%s did not take the sign-in %s", self.label, method)
                    continue
                return

    @property
    def reopen_method(self) -> Optional[str]:
        """The call that reopens a saved session, or None for an agent that keeps none."""
        sessions = self.capabilities.get("sessionCapabilities")
        if isinstance(sessions, dict) and sessions.get("resume") not in (None, False):
            return "session/resume"
        return "session/load" if self.capabilities.get("loadSession") else None

    def offers(self, name: str) -> bool:
        """Whether the agent supports ``session/<name>`` (``sessionCapabilities``)."""
        sessions = self.capabilities.get("sessionCapabilities")
        return isinstance(sessions, dict) and sessions.get(name) not in (None, False)

    def auth_state(self) -> str:
        """``authenticated``, ``not_required``, ``unauthenticated``, or ``unknown`` for an agent
        that does not say (``auth/status``)."""
        auth = self.capabilities.get("auth")
        if not isinstance(auth, dict) or auth.get("status") in (None, False):
            return "unknown"
        try:
            answer = self.request("auth/status", {}, timeout=60)
        except AppServerError as exc:
            if exc.exited:
                raise
            return "unknown"
        state = str((answer or {}).get("state") or "") if isinstance(answer, dict) else ""
        return state if state in ("authenticated", "not_required", "unauthenticated") else "unknown"

    def sign_in(self) -> dict[str, Any]:
        """How the person signs in: ``command`` to run in a terminal and what to enter ``then``;
        ``args`` are what an added agent's own command takes for it."""
        if self.agent.sign_in_command:
            return {"command": self.agent.sign_in_command, "then": self.agent.sign_in_then, "args": []}
        for method in self.methods:
            args = method.get("args")
            if method.get("type") == "terminal" and not method.get("env") and isinstance(args or [], list):
                args = [str(part) for part in args or []]
                return {"command": agents.command_text([self.agent.command, *self.agent.args, *args]),
                        "then": "", "args": args}
        return {"command": "", "then": "", "args": []}

    def request(self, method: str, params: Optional[dict] = None, *,
                timeout: float = REQUEST_TIMEOUT_SECONDS) -> Any:
        if method in ("session/load", "session/resume") and self.reopen_method is None:
            # ACP forbids the call without the capability; the turn starts a session instead.
            raise AppServerError(f"{self.label} does not reopen sessions")
        try:
            answer = super().request(method, params, timeout=timeout)
        except AppServerError as exc:
            if exc.code == AUTH_REQUIRED and method != "authenticate":
                self._note("unauthenticated")
                raise AppServerError(**signed_out(self.label, self.agent.id, self.machine, command=self.sign_in()["command"]),
                                     code=AUTH_REQUIRED, data=exc.data) from exc
            raise
        if method == "session/new":
            self._note("authenticated")
        return answer

    def _note(self, state: str) -> None:
        note_status(self.kept_as, state=state, lists=self.offers("list") and bool(self.capabilities.get("loadSession")),
                    sign_in=self.sign_in())


def start_acp_server(agent: AcpAgent, extra_args: Optional[list[str]] = None,
                     env: Optional[dict[str, str]] = None, *, machine: Any = None, chat: str = "",
                     cwd: str = "") -> AcpAgentServer:
    """Start the agent's ACP server and finish its handshake; on ``machine`` it is the one installed
    there, started in ``cwd`` for the conversation ``chat``."""
    from openprogram.runtime.harnesses import launch
    if agent.missing_env:
        names = ", ".join(agent.missing_env)
        raise AppServerError(
            f"{agent.label} was not started: its environment variable{'s' if len(agent.missing_env) > 1 else ''} "
            f"{names} {'have' if len(agent.missing_env) > 1 else 'has'} no value on this computer. Enter one in "
            f"Settings, Third-Party Clients, or with `openprogram harnesses edit {agent.id} --env NAME=VALUE`.",
            zh=f"{agent.label} 没有启动：它的环境变量 {names} 在这台电脑上没有值。请在“设置 → 第三方客户端”中填写，"
               f"或运行 `openprogram harnesses edit {agent.id} --env NAME=VALUE`。")
    if machine is not None:
        from openprogram.runtime.harnesses import machine as machines
        own = {**dict(agent.env), **(env or {})}
        try:
            argv = [machines.binary(machine, agent.id, agent.label), *agent.args, *(extra_args or [])]
            program = machines.program(machine, argv, cwd=cwd or machines.tools(machine).home, env=own, chat=chat)
        except (machines.MachineAgentError, ConnectionError) as exc:
            raise AppServerError(str(exc), zh=chinese_of(exc)) from exc
        server = AcpAgentServer(agent, argv, env=own, program=program, machine=machine)
    else:
        binary = binary_path(agent)
        if binary is None:
            raise AppServerError(**not_installed(agent.label, agent.id))
        own = {**_path_env(binary), **dict(agent.env), **(env or {})}
        try:
            argv = launch.start_argv([*launch.command(binary), *agent.args, *(extra_args or [])], {**os.environ, **own})
        except launch.CommandLineError as exc:
            raise AppServerError(**not_started(agent.label, exc)) from exc
        server = AcpAgentServer(agent, argv, env=own)
    try:
        server.start()
    except (AppServerError, OSError) as exc:
        tail = server.stderr_tail().splitlines()[-1:] if server.stderr_tail() else []
        running = server.alive
        server.kill()
        why = tail[0] if tail else str(exc)
        if running and not tail:
            typed = agents.command_text([agent.command, *agent.args])
            why = f"`{typed}` runs, but does not answer as an Agent Client Protocol server."
        said = not_started(agent.label, why)
        _note_start(server.kept_as, said["message"])
        raise AppServerError(**said) from exc
    _note_start(server.kept_as, "")
    return server


#: Why an agent's server did not start the last time; the listing shows it until one starts.
_start_errors: dict[str, str] = {}


def _note_start(kept: str, error: str) -> None:
    before = _start_errors.pop(kept, "")
    if error:
        _start_errors[kept] = error
    if error != before:
        _announce()


_pools: dict[str, ProcessPool] = {}
_pools_lock = threading.Lock()


def pool_of(agent_id: str) -> ProcessPool:
    """The agent's processes, each closed when its turn ends: the agent's own program can then
    go on with the session, and none stays signed in and idle."""
    with _pools_lock:
        pool = _pools.get(agent_id)
        if pool is None:
            def start(extra_args: list[str], env: dict[str, str], **there: Any) -> AcpAgentServer:
                agent = agents.on_machine(agent_id) if there else agents.find(agent_id)  # as the config has it now
                if agent is None:
                    raise AppServerError(**REMOVED)
                return start_acp_server(agent, extra_args, env, **there)

            pool = _pools[agent_id] = ProcessPool(starter=start, idle_seconds=0)
            import atexit
            atexit.register(pool.close_all)
        return pool


def forget(agent_id: str) -> None:
    """Look for the agent's program again: its entry changed, or it was installed."""
    _found.pop(agent_id, None)
    _start_errors.pop(agent_id, None)


def forget_kept(agent_id: str) -> None:
    """Drop what was kept of an agent whose command changed or that was removed, here and on every machine."""
    from openprogram.runtime.harnesses.models import forget_readings
    with _models_lock:
        # The names of ``kept_as``: an agent's id has no "@".
        for file in (_cache_file(agent_id), _cache_file(f"{agent_id}.status"),
                     *_cache_file(agent_id).parent.glob(f"{agent_id}@*.json")):
            file.unlink(missing_ok=True)
    forget_readings(agent_id)


# -- sign-in ----------------------------------------------------------------

def saved_status(agent_id: str) -> dict:
    """What the agent last said of its sign-in: ``state``, ``sign_in`` (``command``, ``then``),
    ``lists`` (it lists and reopens its own conversations) and when (``at``)."""
    try:
        data = json.loads(_cache_file(f"{agent_id}.status").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def note_status(agent_id: str, *, state: str, lists: bool, sign_in: dict[str, Any]) -> None:
    """Keep what the agent said; the harness listing shows a change at once."""
    before = saved_status(agent_id)
    said = {"state": state, "lists": lists, "sign_in": sign_in}
    if {key: before.get(key) for key in said} == said:
        return
    try:
        with _models_lock:
            _cache_file(f"{agent_id}.status").write_text(
                json.dumps({**said, "at": time.time()}, ensure_ascii=False), encoding="utf-8")
    except OSError:
        _log.debug("sign-in of %s not kept", agent_id, exc_info=True)
        return
    _announce()


def _announce() -> None:
    """Have the open clients read the harnesses again."""
    from openprogram.runtime.events import emit_ws_frame
    emit_ws_frame({"type": "agent_settings_changed", "data": {}})


def sign_in_argv(agent: AcpAgent) -> tuple[list[str], dict[str, str]]:
    """The agent's own sign-in as a process to run in the person's terminal, and its environment.
    Raises :class:`AppServerError` when the agent names none or its program is not found."""
    from openprogram.runtime.harnesses import launch
    binary = binary_path(agent)
    if binary is None:
        raise AppServerError(**not_installed(agent.label, agent.id))
    env = {**_path_env(binary), **dict(agent.env)}
    if agent.sign_in_command:
        name, *args = agent.sign_in_command.split()
        if name != agent.command:  # Pi signs in with ``pi``, not with its ACP adapter
            import shutil
            found = shutil.which(name, path=env.get("PATH") or os.environ.get("PATH"))
            if found is None:
                raise AppServerError(f"`{name}` was not found on this computer.", zh=f"在这台电脑上没有找到 `{name}`。")
            binary = found
        argv = [*launch.command(binary), *args]
    else:
        kept = saved_status(agent.id).get("sign_in")
        args = kept.get("args") if isinstance(kept, dict) else None
        if not args:
            raise AppServerError(f"{agent.label} does not say how it signs in; see its documentation.",
                                 zh=f"{agent.label} 没有说明如何登录；请查看它的文档。")
        argv = [*launch.command(binary), *agent.args, *map(str, args)]
    try:
        return launch.start_argv(argv, {**os.environ, **env}), env
    except launch.CommandLineError as exc:
        raise AppServerError(f"{agent.label} could not be started: {exc}", zh=f"无法启动 {agent.label}：{exc}") from exc


_check_locks: dict[str, threading.Lock] = {}
_checked: dict[str, float] = {}


def _probe_dir() -> str:
    folder = _cache_file("probe").parent / "probe"
    folder.mkdir(parents=True, exist_ok=True)
    return str(folder)


def check(agent_id: str, machine: Any = None) -> dict:
    """Ask the agent whether it is signed in and, where that leaves nothing behind, for its
    models. Starts its ACP server for as long as that takes; returns :func:`saved_status`, with
    ``error`` when it did not start."""
    agent = agents.find(agent_id) if machine is None else agents.on_machine(agent_id)
    if agent is None or machine is None and binary_path(agent) is None:
        return {}
    from openprogram.runtime.harnesses.session_removal import has_command
    kept = kept_as(agent_id, machine)
    with _models_lock:
        lock = _check_locks.setdefault(kept, threading.Lock())
    asked = time.monotonic()
    with lock:
        if _checked.get(kept, 0.0) > asked:
            return saved_status(kept)  # another asked meanwhile, and this is its answer
        try:
            server = start_acp_server(agent, **({"machine": machine} if machine is not None else {}))
        except AppServerError as exc:
            _log.info("%s could not be checked: %s", agent.label, exc)
            return {**saved_status(kept), "error": str(exc)}
        try:
            state = server.auth_state()
            if state != "unauthenticated" and (
                    server.offers("delete") or machine is None and has_command(agent.provider)):
                state = _read_from_session(server) or state
            server._note("authenticated" if state == "not_required" else state)
        except AppServerError as exc:
            _log.info("%s could not be checked: %s", agent.label, exc)
            return {**saved_status(kept), "error": str(exc)}
        finally:
            server.close()
            _checked[kept] = time.monotonic()
    return saved_status(kept)


def _read_from_session(server: AcpAgentServer) -> Optional[str]:
    """Read the models from a session that is deleted again; the sign-in it shows, if any."""
    cwd = _probe_dir() if server.machine is None else "/tmp"
    try:
        answer = server.request("session/new", {"cwd": cwd, "mcpServers": []}, timeout=120)
    except AppServerError as exc:
        if exc.exited:
            raise
        return "unauthenticated" if exc.code == AUTH_REQUIRED else None
    session_id = answer.get("sessionId") if isinstance(answer, dict) else None
    try:
        rows = remember(server.kept_as, options_of(answer), new_session=True, images=server.takes_images)
        from openprogram.runtime.harnesses.models import remember_models
        remember_models(server.agent.id, rows, server.machine)
        _announce()
    finally:
        if session_id:
            from openprogram.runtime.harnesses.session_removal import remove
            try:
                if server.offers("delete"):
                    server.request("session/delete", {"sessionId": session_id}, timeout=30)
                else:
                    server.close()  # its command finds a session nobody has open
                    if not remove(server.agent.provider, str(session_id), cwd):
                        raise AppServerError("its command did not delete it")
            except AppServerError:
                _log.warning("%s kept the session %s it was asked to delete", server.label, session_id)
    return "authenticated"


def check_later(agent_id: str, machine: Any = None) -> None:
    """:func:`check` in the background, for an agent the person just picked."""
    threading.Thread(target=check, args=(agent_id, *([machine] if machine is not None else [])),
                     name=f"acp-check-{agent_id}", daemon=True).start()


# -- models and thinking levels ---------------------------------------------

def _rows(options: Any) -> list[dict]:
    """A select option's values, its groups flattened; duplicate labels across groups are qualified."""
    rows: list[dict] = []
    groups: list[str] = []
    for entry in options if isinstance(options, list) else []:
        if isinstance(entry, dict):
            is_group = isinstance(entry.get("options"), list)
            group_name = str(entry.get("name") or entry.get("group") or "").strip() if is_group else ""
            for row in entry["options"] if is_group else [entry]:
                if isinstance(row, dict) and row.get("value"):
                    rows.append({"value": str(row["value"]), "name": str(row.get("name") or row["value"])})
                    groups.append(group_name)
    name_groups: dict[str, set[str]] = {}
    for row, group_name in zip(rows, groups):
        if group_name:
            name_groups.setdefault(row["name"], set()).add(group_name)
    for row, group_name in zip(rows, groups):
        if group_name and len(name_groups.get(row["name"], ())) > 1:
            row["name"] = f"{row['name']} · {group_name}"
    return rows


def _role(option: dict) -> Optional[str]:
    category, name = option.get("category"), option.get("id")
    if category == "model" or (not category and name == "model"):
        return "model"
    if category == "thought_level" or (not category and name in _EFFORT_IDS):
        return "reasoning_effort"
    return None


def options_of(answer: Any) -> list[dict]:
    """A session's model and thinking level in an answer, as ``{"id": "model" or
    "reasoning_effort", "config_id", "currentValue", "options"}``. ``config_id`` is the agent's
    own id of the option, None for a model set with ``session/set_model``."""
    if not isinstance(answer, dict):
        return []
    found: dict[str, dict] = {}
    for option in answer.get("configOptions") or []:
        if not isinstance(option, dict) or not option.get("id") or option.get("type") not in (None, "select"):
            continue
        role = _role(option)
        rows = _rows(option.get("options"))
        if role and role not in found and rows:
            found[role] = {"id": role, "config_id": str(option["id"]),
                           "currentValue": option.get("currentValue"), "options": rows}
    if "model" not in found:
        from openprogram.runtime.harnesses.hermes.client import options_of as offered_models
        for option in offered_models(answer):
            found["model"] = {**option, "config_id": None}
    return list(found.values())


def option(options: list[dict], role: str) -> Optional[dict]:
    return next((o for o in options if o.get("id") == role), None)


def levels(options: list[dict]) -> list[str]:
    """The thinking levels a session offers; its ``default`` value is not a level."""
    thinking = option(options, "reasoning_effort")
    return [row["value"] for row in thinking["options"] if row["value"] != "default"] if thinking else []


#: What the listing offers before a conversation has seen an agent's models: the agent's own choice.
DEFAULT_MODEL = {"id": "default", "label": "Default", "default": True, "efforts": [], "default_effort": None,
                 "images": True, "personality": False}

_models_lock = threading.Lock()


def _cache_file(agent_id: str) -> Path:
    """``cache/acp/<agent>.json``, made again when lost."""
    try:
        from openprogram.state.paths import get_state_dir
        root = Path(get_state_dir())
    except Exception:  # noqa: BLE001
        import tempfile
        root = Path(tempfile.gettempdir())
    folder = root / "cache" / "acp"
    folder.mkdir(parents=True, exist_ok=True)
    return folder / f"{agent_id}.json"


def _saved(agent_id: str) -> list[dict]:
    try:
        data = json.loads(_cache_file(agent_id).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    return [row for row in data if isinstance(row, dict) and row.get("id")] if isinstance(data, list) else []


def saved_models(agent_id: str) -> list[dict]:
    with _models_lock:
        return _saved(agent_id)


def remember(agent_id: str, options: list[dict], *, new_session: bool, images: bool = True) -> list[dict]:
    """Keep the models a session offers, and the thinking levels of the one it is on: an agent
    offers the levels of the current model only. ``new_session`` says the current values are
    the agent's own defaults. Returns what is kept."""
    offered = option(options, "model")
    if offered is None:
        return []
    current = offered.get("currentValue")
    thinking = option(options, "reasoning_effort")
    with _models_lock:
        before = {row["id"]: row for row in _saved(agent_id)}
        rows = []
        for entry in offered["options"]:
            kept = before.get(entry["value"], {})
            row = {**DEFAULT_MODEL, "id": entry["value"], "label": entry["name"], "images": images,
                   "default": entry["value"] == current if new_session else bool(kept.get("default")),
                   "efforts": kept.get("efforts") or [], "default_effort": kept.get("default_effort")}
            if entry["value"] == current:
                row["efforts"] = levels(options)
                if new_session:
                    now = (thinking or {}).get("currentValue")
                    row["default_effort"] = now if now in row["efforts"] else None
            rows.append(row)
        if rows != list(before.values()):
            try:
                _cache_file(agent_id).write_text(json.dumps(rows, ensure_ascii=False), encoding="utf-8")
            except OSError:
                _log.debug("models of %s not saved", agent_id, exc_info=True)
    return rows


def status_now(agent: AcpAgent, machine: Any = None) -> dict[str, Any]:
    """The part of an agent's listing that changes between two readings of its program."""
    status = saved_status(kept_as(agent.id, machine))
    kept = status.get("sign_in")
    sign_in = kept if isinstance(kept, dict) else {}
    return {
        "signedIn": status.get("state") != "unauthenticated",
        "signIn": {"state": status.get("state") or "unknown",
                   "command": agent.sign_in_command or str(sign_in.get("command") or ""),
                   "then": agent.sign_in_then or str(sign_in.get("then") or "")},
        "listsSessions": status.get("lists"),  # None: it has not been asked
        "missingEnv": list(agent.missing_env),
        "checkError": _start_errors.get(kept_as(agent.id, machine)),  # None: it started, or was not started
    }


def read_agent(agent_id: str, machine: Any = None) -> dict[str, Any]:
    """What the agent on this computer, or on ``machine``, is (``GET /api/harnesses``), read without
    its ACP server.

    ``signedIn`` is false only for an agent that said so; ``signIn`` is how the person signs in."""
    agent = agents.find(agent_id) if machine is None else agents.on_machine(agent_id)
    entry: dict[str, Any] = {
        "id": agent_id, "provider": f"{agent_id}-harness", "label": agent.label if agent else agent_id,
        "acp": True, "installed": False, "version": "", "signedIn": False, "models": [],
        "agents": [{"id": "default", "label": "Default", "kind": "default", "default": True}],
    }
    if machine is not None:
        from openprogram.runtime.harnesses.machine import find as find_there
        there = find_there(machine, agent_id)
        binary, version = there if there is not None else (None, "")
    else:
        binary = binary_path(agent) if agent else None
        version = binary_version(agent, binary) if agent and binary else ""
    if agent is None or binary is None:
        return entry
    entry["installed"] = True
    entry.update(status_now(agent, machine))
    entry["version"] = version
    entry["models"] = saved_models(kept_as(agent_id, machine)) or [dict(DEFAULT_MODEL)]
    return entry
