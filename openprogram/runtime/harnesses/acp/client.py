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

Nothing lists the models without opening a session, which would write one into the person's
own history and start their MCP servers, so an agent is listed with its default until a
conversation has seen its models; those are kept in OpenProgram's cache.
"""
from __future__ import annotations

import json
import logging
import os
import threading
import time
from pathlib import Path
from typing import Any, Optional

from openprogram.runtime.harnesses.acp import agents
from openprogram.runtime.harnesses.acp.agents import AcpAgent
from openprogram.runtime.harnesses.codex.client import REQUEST_TIMEOUT_SECONDS, AppServerError, ProcessPool
from openprogram.runtime.harnesses.deepseek.client import AcpServer

_log = logging.getLogger(__name__)

#: ACP's ``auth_required`` error.
AUTH_REQUIRED = -32000
#: How long a lookup that found no program is kept.
_MISSING_SECONDS = 300.0
#: Option ids that name a thinking level, for an agent that gives its options no category.
_EFFORT_IDS = frozenset({"reasoning_effort", "effort", "thought_level", "thinking", "thinking_level"})


# -- the program ------------------------------------------------------------

_found: dict[str, tuple[Optional[str], float]] = {}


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
    path, at = _found.get(agent.id, (None, 0.0))
    if path and Path(path).is_file():
        return path
    if agent.id in _found and path is None and time.monotonic() - at < _MISSING_SECONDS:
        return None
    refused = None
    if agent.id == "copilot":
        # VS Code puts a ``copilot`` launcher of its own on PATH, which only offers an install.
        from openprogram.models.gateway.agents.copilot import editor_launcher
        refused = editor_launcher
    path = agents.on_path(agent.command, os.environ.get("PATH", "").split(os.pathsep), refused)
    if path is None:
        from openprogram.runtime.harnesses.claude_code.client import which_in_login_shell
        path = which_in_login_shell(agent.command)
        if path and refused is not None and refused(path):
            path = None
    _found[agent.id] = (path, time.monotonic())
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
    """What the program prints for ``--version``, kept until it changes; an agent the person
    added is not asked, as nothing says what its command does with that argument."""
    if not agent.has_version:
        return ""
    from openprogram.runtime.harnesses.hermes.client import binary_version as version_of
    return version_of(binary)


# -- the ACP server ---------------------------------------------------------

class AcpAgentServer(AcpServer):
    """One agent's ACP server process."""

    def __init__(self, agent: AcpAgent, argv: list[str], *, env: Optional[dict[str, str]] = None) -> None:
        super().__init__(argv, env=env)
        self.agent = agent
        self.label = agent.label
        self.thread_name = f"{agent.id}-acp"
        self.capabilities: dict = {}

    def _initialized(self, answer: dict) -> None:
        offered = answer.get("agentCapabilities")
        self.capabilities = offered if isinstance(offered, dict) else {}
        methods = {str(m.get("id")) for m in answer.get("authMethods") or [] if isinstance(m, dict)}
        for method, variable in self.agent.auth_methods:
            if method in methods and (not variable or os.environ.get(variable) or self.env.get(variable)):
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

    def request(self, method: str, params: Optional[dict] = None, *,
                timeout: float = REQUEST_TIMEOUT_SECONDS) -> Any:
        if method in ("session/load", "session/resume") and self.reopen_method is None:
            # ACP forbids the call without the capability; the turn starts a session instead.
            raise AppServerError(f"{self.label} does not reopen sessions")
        try:
            return super().request(method, params, timeout=timeout)
        except AppServerError as exc:
            if exc.code == AUTH_REQUIRED and method != "authenticate":
                raise AppServerError(f"not signed in. {self.agent.sign_in}, then send the message again.",
                                     code=AUTH_REQUIRED, data=exc.data) from exc
            raise


def start_acp_server(agent: AcpAgent, extra_args: Optional[list[str]] = None,
                     env: Optional[dict[str, str]] = None) -> AcpAgentServer:
    from openprogram.runtime.harnesses import launch
    binary = binary_path(agent)
    if binary is None:
        raise AppServerError(f"{agent.label} is not installed on this computer.")
    own = {**_path_env(binary), **dict(agent.env), **(env or {})}
    try:
        argv = launch.start_argv([*launch.command(binary), *agent.args, *(extra_args or [])], {**os.environ, **own})
    except launch.CommandLineError as exc:
        raise AppServerError(f"{agent.label} did not start: {exc}") from exc
    server = AcpAgentServer(agent, argv, env=own)
    try:
        server.start()
    except (AppServerError, OSError) as exc:
        tail = server.stderr_tail().splitlines()[-1:] if server.stderr_tail() else []
        server.kill()
        raise AppServerError(f"{agent.label} did not start: {tail[0] if tail else exc}") from exc
    return server


_pools: dict[str, ProcessPool] = {}
_pools_lock = threading.Lock()


def pool_of(agent_id: str) -> ProcessPool:
    """The agent's processes, each closed when its turn ends: the agent's own program can then
    go on with the session, and none stays signed in and idle."""
    with _pools_lock:
        pool = _pools.get(agent_id)
        if pool is None:
            def start(extra_args: list[str], env: dict[str, str]) -> AcpAgentServer:
                agent = agents.find(agent_id)  # as the config has it now
                if agent is None:
                    raise AppServerError("This agent was removed from OpenProgram.")
                return start_acp_server(agent, extra_args, env)

            pool = _pools[agent_id] = ProcessPool(starter=start, idle_seconds=0)
            import atexit
            atexit.register(pool.close_all)
        return pool


def forget(agent_id: str) -> None:
    """Look for the agent's program again: its entry changed."""
    _found.pop(agent_id, None)


# -- models and thinking levels ---------------------------------------------

def _rows(options: Any) -> list[dict]:
    """A select option's values, its groups flattened."""
    rows: list[dict] = []
    for entry in options if isinstance(options, list) else []:
        if isinstance(entry, dict):
            for row in entry["options"] if isinstance(entry.get("options"), list) else [entry]:
                if isinstance(row, dict) and row.get("value"):
                    rows.append({"value": str(row["value"]), "name": str(row.get("name") or row["value"])})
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


def read_agent(agent_id: str) -> dict[str, Any]:
    """What the agent on this computer is (``GET /api/harnesses``), read without its ACP server.

    ``signedIn`` stands for installed: only a session tells whether an agent is signed in, and
    a turn it refuses says how to sign in."""
    agent = agents.find(agent_id)
    entry: dict[str, Any] = {
        "id": agent_id, "provider": f"{agent_id}-harness", "label": agent.label if agent else agent_id,
        "installed": False, "version": "", "signedIn": False, "models": [],
        "agents": [{"id": "default", "label": "Default", "kind": "default", "default": True}],
    }
    binary = binary_path(agent) if agent else None
    if agent is None or binary is None:
        return entry
    entry["installed"] = entry["signedIn"] = True
    entry["version"] = binary_version(agent, binary)
    entry["models"] = saved_models(agent_id) or [dict(DEFAULT_MODEL)]
    return entry
