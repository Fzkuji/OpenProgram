"""The outside agents installed on this computer, their sign-in and models (``GET /api/harnesses``).

Read through a short-lived ``codex app-server`` as the Worker starts and kept;
a reading older than a few minutes is still answered and read again in the
background, so opening the Harness menu never waits on a process.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import logging
from pathlib import Path
import threading
import time
from typing import Any, Optional

from openprogram.runtime.harnesses.acp.agents import BUILT_IN as _ACP_AGENTS

_log = logging.getLogger(__name__)

#: How long one reading of a harness is reused.
CACHE_SECONDS = 300.0
#: How soon a reading that found no models is read again.
RETRY_SECONDS = 15.0

_cache: dict[str, tuple[float, dict]] = {}
_cache_lock = threading.Lock()
_read_locks: dict[str, threading.Lock] = {}


def _codex_models(data: list[dict]) -> list[dict]:
    models = []
    for row in data or []:
        if not isinstance(row, dict) or row.get("hidden"):
            continue
        efforts = [
            str(level.get("reasoningEffort"))
            for level in row.get("supportedReasoningEfforts") or []
            if isinstance(level, dict) and level.get("reasoningEffort")
        ]
        models.append({
            "id": str(row.get("id") or row.get("model") or ""),
            "label": str(row.get("displayName") or row.get("id") or ""),
            "default": bool(row.get("isDefault")),
            "efforts": efforts,
            "default_effort": row.get("defaultReasoningEffort"),
            "images": "image" in (row.get("inputModalities") or ["text", "image"]),
            "personality": bool(row.get("supportsPersonality")),
        })
    return [model for model in models if model["id"]]


#: Codex's personalities (``personality`` on ``thread/start`` and ``turn/start``).
PERSONALITIES = (("pragmatic", "Pragmatic"), ("friendly", "Friendly"), ("none", "Plain"))


def _codex_agents(config: dict) -> list[dict]:
    """What Codex offers in place of an Agent: its own default, the profiles
    in its ``config.toml`` (``[profiles.<name>]``), and its personalities
    (only some models take one; ``models[].personality`` says which)."""
    agents: list[dict] = [{"id": "default", "label": "Default", "kind": "default", "default": True}]
    profiles = config.get("profiles") if isinstance(config.get("profiles"), dict) else {}
    agents += [{"id": f"profile:{name}", "label": str(name), "kind": "profile"} for name in sorted(profiles)]
    agents += [{"id": f"personality:{value}", "label": label, "kind": "personality"}
               for value, label in PERSONALITIES]
    return agents


def read_codex(machine: Any = None) -> dict:
    """What Codex on this computer, or on ``machine``, is: installed, version, sign-in, plan and models."""
    from openprogram.runtime.harnesses.codex.client import AppServerError, binary_path, binary_version, start_app_server

    entry: dict[str, Any] = {
        "id": "codex", "provider": "codex-harness", "label": "Codex",
        "installed": False, "version": "", "signedIn": False, "models": [], "agents": [],
    }
    there = _find_there(machine, "codex")
    binary = binary_path() if machine is None else there[0] if there else None
    if binary is None:
        return entry
    entry["installed"] = True
    entry["version"] = there[1] if there else binary_version(binary)
    try:
        server = start_app_server(**({"machine": machine} if machine is not None else {}))
    except (AppServerError, OSError) as exc:
        _log.info("Codex could not be read: %s", exc)
        entry["error"] = "not_started"
        return entry
    from openprogram.runtime.harnesses.codex.rate_limits import watch
    watch(server)  # beside the reads below, which it does not hold up
    try:
        try:
            account = (server.request("account/read", {}, timeout=15) or {}).get("account")
        except AppServerError:
            account = None
        if isinstance(account, dict):
            entry["signedIn"] = True
            entry["account"] = str(account.get("type") or "")
            if account.get("planType"):
                entry["plan"] = str(account["planType"])
        listing = server.request("model/list", {}, timeout=20) or {}
        entry["models"] = _codex_models(listing.get("data") or [])
        try:
            config = (server.request("config/read", {}, timeout=15) or {}).get("config") or {}
        except AppServerError:
            config = {}
        entry["agents"] = _codex_agents(config if isinstance(config, dict) else {})
        if machine is not None:
            return entry  # how it was installed is read from the files of this computer
        try:
            from openprogram.runtime.harnesses.codex.maintenance import update_info
            entry.update(update_info(binary, entry["version"], entry["models"]))
        except Exception:  # noqa: BLE001 - the listing stands without update details
            _log.debug("Codex update details could not be read", exc_info=True)
    except AppServerError as exc:
        _log.info("Codex models could not be read: %s", exc)
    finally:
        server.close()
    return entry


def _probe_dir() -> Path:
    try:
        from openprogram.state.paths import get_state_dir
        root = Path(get_state_dir())
    except Exception:  # noqa: BLE001
        import tempfile
        root = Path(tempfile.gettempdir())
    folder = root / "cache" / "deepseek-harness-probe"
    folder.mkdir(parents=True, exist_ok=True)
    return folder


def _forget_dsh_session(session_id: str) -> None:
    """Remove a session the listing opened only to read its options."""
    import shutil
    from openprogram.runtime.harnesses.deepseek.client import dsh_home
    home = dsh_home()
    for folder in (home / "sessions").glob(f"*/{session_id}"):
        shutil.rmtree(folder, ignore_errors=True)
        try:
            folder.parent.rmdir()  # the probe folder's own, when it is empty
        except OSError:
            pass
    (home / "storages" / "session_projcache" / "sessions" / f"{session_id}.json").unlink(missing_ok=True)


def read_deepseek() -> dict:
    """What DeepSeek Harness on this computer is: installed, version, sign-in and models.

    Its models are what a session offers: the ones a turn here last saw, or
    else those of a session opened for the reading and removed again."""
    from openprogram.runtime.harnesses.deepseek import client

    entry: dict[str, Any] = {
        "id": "deepseek-harness", "provider": "deepseek-harness", "label": "DeepSeek Harness",
        "installed": False, "version": "", "signedIn": False, "models": [],
        # Its agent is its own; the Agent chip shows it as Default.
        "agents": [{"id": "default", "label": "Default", "kind": "default", "default": True}],
    }
    if client.binary_path() is None:
        return entry
    entry["installed"] = True
    entry["version"] = client.app_version()
    entry["signedIn"] = client.signed_in()
    options = _seen_options.get("deepseek-harness")
    if options is None:
        try:
            server = client.start_acp_server()
        except (client.AppServerError, OSError) as exc:
            _log.info("DeepSeek Harness could not be read: %s", exc)
            entry["error"] = "not_started"
            return entry
        session_id = None
        try:
            answer = server.request("session/new", {"cwd": str(_probe_dir()), "mcpServers": []}, timeout=60) or {}
            session_id = answer.get("sessionId")
            options = answer.get("configOptions") or []
            if session_id:
                try:
                    server.request("session/close", {"sessionId": session_id}, timeout=15)
                except client.AppServerError:
                    pass
        except client.AppServerError as exc:
            _log.info("DeepSeek Harness models could not be read: %s", exc)
            options = []
        finally:
            server.close()
            if session_id:
                _forget_dsh_session(session_id)
        if options:
            _seen_options["deepseek-harness"] = options  # the next reading opens no session
    entry["models"] = client.read_options(options)[0]
    return entry


#: The config options a live session of each harness last offered.
_seen_options: dict[str, list] = {}


def remember_options(harness_id: str, options: list) -> None:
    """Keep the models a session offered as the harness's listing."""
    if not options:
        return
    _seen_options[harness_id] = options
    with _cache_lock:
        cached = _cache.get(harness_id)
    if cached and harness_id in ("deepseek-harness", "gemini-cli", "hermes"):
        if harness_id == "gemini-cli":
            from openprogram.runtime.harnesses.gemini_cli.client import read_options
        elif harness_id == "hermes":
            from openprogram.runtime.harnesses.hermes.client import read_options
        else:
            from openprogram.runtime.harnesses.deepseek.client import read_options
        entry = {**cached[1], "models": read_options(options)[0]}
        with _cache_lock:
            _cache[harness_id] = (cached[0], entry)


def read_gemini_cli() -> dict:
    """What Gemini CLI on this computer is: installed, version, sign-in and models.

    Read without starting it: the version from its npm package, the models a
    turn here last saw (kept across restarts), else its own default. Only a
    session lists its models, and opening one would write a project and a
    session into the person's ``~/.gemini`` and start their MCP servers."""
    from openprogram.runtime.harnesses.gemini_cli import client

    entry: dict[str, Any] = {
        "id": "gemini-cli", "provider": "gemini-cli-harness", "label": "Gemini CLI",
        "installed": False, "version": "", "signedIn": False, "models": [],
        "agents": [{"id": "default", "label": "Default", "kind": "default", "default": True}],
    }
    binary = client.binary_path()
    if binary is None:
        return entry
    entry["installed"] = True
    entry["version"] = client.binary_version(binary)
    entry["signedIn"] = client.sign_in_now()[0]
    options = _seen_options.get("gemini-cli") or client.saved_options()
    entry["models"] = client.read_options(options)[0] or [dict(client.DEFAULT_MODEL)]
    return entry


def _find_there(machine: Any, harness_id: str) -> Optional[tuple[str, str]]:
    if machine is None:
        return None
    from openprogram.runtime.harnesses.machine import find
    return find(machine, harness_id)


def read_claude_code(machine: Any = None) -> dict:
    """What Claude Code on this computer, or on ``machine``, is: installed, version, sign-in, models and agents.

    Read from its ``initialize`` answer, which starts no turn (T3 Code merges
    the same answer's models into its own list)."""
    from openprogram.runtime.harnesses.claude_code import account, client

    entry: dict[str, Any] = {
        "id": "claude-code", "provider": "claude-code-harness", "label": "Claude Code",
        "installed": False, "version": "", "signedIn": False, "models": [], "agents": [],
    }
    there = _find_there(machine, "claude-code")
    binary = client.binary_path() if machine is None else there[0] if there else None
    if binary is None:
        return entry
    entry["installed"] = True
    entry["version"] = there[1] if there else client.binary_version(binary)
    marked = account.mark() if machine is None else ""  # before it starts: a sign-in made meanwhile is another mark
    try:
        answer = client.read_listing(binary, **({"machine": machine} if machine is not None else {}))
    except (client.ClaudeError, OSError) as exc:
        _log.info("Claude Code could not be read: %s", exc)
        if machine is None:
            account.keep(None, None, marked)
        entry["error"] = "not_started"
        return entry
    if machine is None:
        account.keep(None, answer, marked)  # how it is signed in is added at each reading of the entry
    else:
        # A Claude Code too old to report an account says nothing of it: not taken for signed out.
        entry["ownSignIn"] = account.says_own(answer) if isinstance(answer.get("account"), dict) else None
        entry["signedIn"] = entry["ownSignIn"] is not False
    entry["models"] = [{
        "id": str(row.get("value")), "label": str(row.get("displayName") or row.get("value")),
        "default": row.get("value") == "default",
        "efforts": [str(level) for level in row.get("supportedEffortLevels") or []],
        "default_effort": None, "images": True, "personality": False,
    } for row in answer.get("models") or [] if isinstance(row, dict) and row.get("value")]
    agents = [{"id": "default", "label": "Default", "kind": "default", "default": True}]
    for agent in answer.get("agents") or []:
        name = agent.get("name") if isinstance(agent, dict) else agent
        if name:
            agents.append({"id": f"agent:{name}", "label": str(name), "kind": "agent"})
    entry["agents"] = agents
    return entry


def read_antigravity() -> dict:
    """What Antigravity on this computer is: its app, its ``agy`` CLI, or both; the version
    and models of the one a new conversation starts in.

    Read without starting either (``agy models`` aside, which starts no conversation);
    signed in is their own sign-in, which a turn here uses as it is."""
    from openprogram.runtime.harnesses.antigravity import agy, client

    binary = agy.binary_path()
    app = client.installed()
    entry: dict[str, Any] = {
        "id": "antigravity", "provider": "antigravity-harness", "label": "Antigravity",
        "installed": app or binary is not None, "version": "", "signedIn": False, "models": [],
        "agents": [{"id": "default", "label": "Default", "kind": "default", "default": True}],
        "cli": {"installed": binary is not None, "version": agy.binary_version(binary) if binary else ""},
    }
    if not entry["installed"]:
        return entry
    entry["version"] = client.app_version() if app else entry["cli"]["version"]
    entry["signedIn"] = True
    if app:
        entry["models"] = [dict(model) for model in client.MODELS]
    else:
        entry["models"] = agy.models(binary) or [{"id": "default", "label": "Default", "default": True}]
    return entry


def read_hermes() -> dict:
    """What Hermes Agent on this computer is: installed, version, set up and models (read without a session)."""
    from openprogram.runtime.harnesses.hermes import client
    return client.read_hermes(_seen_options.get("hermes"))


def read_cursor() -> dict:
    """What ``cursor-agent`` on this computer is: installed, version, sign-in and models.

    Read without starting a turn: the version from ``--version``, the sign-in from what
    it keeps (no credential's value is read), and a short list of its models."""
    from openprogram.runtime.harnesses.cursor import client

    entry: dict[str, Any] = {
        "id": "cursor", "provider": "cursor-harness", "label": "Cursor",
        "installed": False, "version": "", "signedIn": False, "models": [],
        "agents": [{"id": "default", "label": "Default", "kind": "default", "default": True}],
    }
    binary = client.binary_path()
    if binary is None:
        return entry
    entry["installed"] = True
    entry["version"] = client.binary_version(binary)
    entry["signedIn"] = client.signed_in()
    entry["models"] = [dict(model) for model in client.MODELS]
    return entry


_READERS = {"codex": read_codex, "claude-code": read_claude_code, "deepseek-harness": read_deepseek,
            "gemini-cli": read_gemini_cli, "antigravity": read_antigravity, "hermes": read_hermes, "cursor": read_cursor}


def register(agent_id: str) -> None:
    """List an ACP agent (``harnesses.acp.agents``)."""
    def read() -> dict:
        from openprogram.runtime.harnesses.acp.client import read_agent
        return read_agent(agent_id)
    _READERS[agent_id] = read


def unregister(agent_id: str) -> None:
    _READERS.pop(agent_id, None)
    forget_readings(agent_id)


def forget_readings(agent_id: str) -> None:
    """Read the agent anew at the next question, on this computer and on every machine."""
    with _cache_lock:
        for key in [key for key in _cache if key.partition("@")[0] == agent_id]:
            del _cache[key]


for _agent_id in _ACP_AGENTS:
    register(_agent_id)


def remember_models(harness_id: str, models: list[dict], machine: Any = None) -> None:
    """Show the models a session offered in the kept reading of an ACP agent."""
    key = _cache_key(harness_id, machine)
    with _cache_lock:
        cached = _cache.get(key)
        if cached and models:
            _cache[key] = (cached[0], {**cached[1], "models": models})


# -- an agent on another machine ----------------------------------------------

def _cache_key(harness_id: str, machine: Any = None) -> str:
    """The name a reading is kept under: one of another machine, or of the same one reached another
    way, is another reading."""
    if machine is None:
        return harness_id
    from openprogram.runtime.harnesses.machine import connection_mark, kept_as
    return f"{kept_as(harness_id, machine)}#{connection_mark(machine)}"


def _provider_label(harness_id: str) -> tuple[str, str]:
    from openprogram.runtime.harnesses.acp.agents import on_machine
    known = {"codex": "Codex", "claude-code": "Claude Code", "deepseek-harness": "DeepSeek Harness",
             "antigravity": "Antigravity", "cursor": "Cursor"}
    agent = on_machine(harness_id)
    provider = "deepseek-harness" if harness_id == "deepseek-harness" else f"{harness_id}-harness"
    return provider, known.get(harness_id) or (agent.label if agent else harness_id)


def _read_there(harness_id: str, machine: Any) -> dict:
    """The agent ``harness_id`` on ``machine``, with what the person does there when it is missing or
    signed out (``setup``). ``error``: ``this_computer_only``, ``unreachable`` or ``not_started``."""
    from openprogram.runtime.harnesses import machine as machines
    provider, label = _provider_label(harness_id)
    entry: dict[str, Any] = {"id": harness_id, "provider": provider, "label": label, "installed": False, "version": "",
                             "signedIn": False, "models": [], "agents": []}
    if not machines.runs_there(harness_id):
        return {**entry, "error": "this_computer_only"}
    try:
        if harness_id == "codex":
            entry = read_codex(machine)
        elif harness_id == "claude-code":
            entry = read_claude_code(machine)
        else:
            from openprogram.runtime.harnesses.acp.client import read_agent
            entry = read_agent(harness_id, machine)
    except ConnectionError as exc:
        return {**entry, "error": "unreachable", "detail": str(exc)}
    entry["gateway"] = machines.reaches_gateway(machine)
    if not entry["installed"] or not entry["signedIn"]:
        entry["setup"] = machines.setup(machine, harness_id)
    return entry


def _now_there(harness_id: str, entry: dict, machine: Any) -> dict:
    """What of a kept reading changes without a new one."""
    if not entry.get("installed"):
        return entry
    from openprogram.runtime.harnesses import machine as machines
    if harness_id == "claude-code" and entry.get("ownSignIn") is False and machine.method == "wsl":
        from openprogram.runtime.harnesses.claude_code.client import settings_key
        key = settings_key() is not None
        entry = {**entry, "signedIn": key, "usesSettingsKey": key}
    elif "signIn" in entry:
        from openprogram.runtime.harnesses.acp import agents, client
        agent = agents.on_machine(harness_id)
        if agent is not None:
            entry = {**entry, **client.status_now(agent, machine)}
    if not entry.get("signedIn") and "setup" not in entry:
        entry = {**entry, "setup": machines.setup(machine, harness_id)}
    from openprogram.runtime.harnesses.session_removal import keeps_copy
    return {**entry, "keepsPrivateCopy": keeps_copy(entry["provider"], machine.id)}


def _read_added_agents() -> None:
    """Register the ACP agents in the config; an unreadable config leaves the others listed."""
    try:
        from openprogram.runtime.harnesses.acp.agents import sync
        sync()
    except Exception:  # noqa: BLE001
        _log.warning("added ACP agents not read", exc_info=True)


def list_harnesses(*, refresh: bool = False, machine: Any = None) -> list[dict]:
    """Every harness OpenProgram can drive, as this computer has it, or as ``machine`` does."""
    _read_added_agents()
    harness_ids = tuple(_READERS)
    if machine is None and refresh:
        for harness_id in harness_ids:
            _look_again(harness_id)
    if machine is not None and refresh:
        from openprogram.runtime.harnesses.machine import tools
        try:
            tools(machine, older=0.0)  # one search serves every reading below
        except ConnectionError:
            pass  # each reading says so
    # On another machine each reading is a connection of its own: fewer at once.
    workers = len(harness_ids) if machine is None else 3
    with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="harness-list") as pool:
        return list(pool.map(lambda hid: read_harness(hid, refresh=refresh, machine=machine), harness_ids))


def read_harness(harness_id: str, *, refresh: bool = False, machine: Any = None) -> dict:
    """The harness as last read, its sign-in as it is now; on ``machine`` when it is given."""
    if machine is not None:
        return _now_there(harness_id, _read_harness(harness_id, refresh=refresh, machine=machine), machine)
    entry = _read_harness(harness_id, refresh=refresh)
    if entry.get("installed") and entry.get("provider"):
        # Whether a private chat that ran in it leaves a copy there (the hint of the private chat button).
        from openprogram.runtime.harnesses.session_removal import keeps_copy
        entry = {**entry, "keepsPrivateCopy": keeps_copy(entry["provider"])}
    if harness_id == "claude-code" and entry.get("installed"):
        # A login or a Model Services key added or removed since shows at once: the reading
        # is taken again when Claude Code's own files say another account.
        from openprogram.runtime.harnesses.claude_code import account, client
        reading = account.kept()
        if reading is None:
            reading = account.read()
            entry = _read_harness(harness_id)
        if reading.own is not None:
            key = None if reading.own else client.settings_key()
            entry = {**entry, "signedIn": reading.own or key is not None, "usesSettingsKey": key is not None}
    elif harness_id == "cursor" and entry.get("installed"):
        # A `cursor-agent login` since shows at once.
        from openprogram.runtime.harnesses.cursor import client
        entry = {**entry, "signedIn": client.signed_in()}
    elif harness_id == "gemini-cli" and entry.get("installed"):
        from openprogram.runtime.harnesses.gemini_cli import client
        signed_in, key = client.sign_in_now()
        entry = {**entry, "signedIn": signed_in, "usesSettingsKey": key is not None}
    elif harness_id == "antigravity" and entry.get("installed"):
        from openprogram.runtime.harnesses.antigravity import client
        entry = {**entry, "permissionPreset": client.normalize_permission_preset(client.permission_preset())}
    elif entry.get("installed") and "signIn" in entry:
        # What an ACP agent said since: a turn it refused, a sign-in made in a terminal.
        from openprogram.runtime.harnesses.acp import agents, client
        agent = agents.find(harness_id)
        if agent is not None:
            entry = {**entry, **client.status_now(agent)}
    if not entry.get("installed") or not entry.get("signedIn") and "signIn" not in entry and not entry.get("error"):
        # What to run for it: an ACP agent that is signed out has its command in ``signIn``.
        from openprogram.runtime.harnesses.machine import setup_here
        setup = setup_here(harness_id)
        if setup is not None and (setup["install"] or setup["url"] or entry.get("installed")):
            entry = {**entry, "setup": setup}
    return entry


def _look_again(harness_id: str) -> None:
    """Search for the agent's program anew: a search that found none is kept for minutes, the login
    shell's PATH for an hour, and the person asks because they just installed it."""
    from openprogram.runtime.harnesses.acp import agents, client
    from openprogram.runtime.harnesses.claude_code import client as claude_code
    claude_code.forget_login_path()
    if harness_id == "gemini-cli":
        from openprogram.runtime.harnesses.gemini_cli import client as gemini
        gemini._found.clear()
    elif harness_id == "hermes":
        from openprogram.runtime.harnesses.hermes import client as hermes
        hermes._found.clear()
    elif harness_id == "cursor":
        from openprogram.runtime.harnesses.cursor import client as cursor
        cursor._found = (None, 0.0)
    elif harness_id == "antigravity":
        from openprogram.runtime.harnesses.antigravity import agy
        agy._found = (None, 0.0)
    elif agents.find(harness_id) is not None:
        client.forget(harness_id)


def _read_harness(harness_id: str, *, refresh: bool = False, machine: Any = None) -> dict:
    """The harness as last read. An old reading is returned at once and read
    again in the background, so only the very first reading waits."""
    if harness_id not in _READERS:
        _read_added_agents()
    key = _cache_key(harness_id, machine)
    now = time.monotonic()
    with _cache_lock:
        cached = _cache.get(key)
        lock = _read_locks.setdefault(key, threading.Lock())
    if cached and not refresh:
        if now - cached[0] >= CACHE_SECONDS and not lock.locked():
            threading.Thread(target=_read_harness, args=(harness_id,), kwargs={"refresh": True, "machine": machine},
                             daemon=True, name=f"harness-read-{harness_id}").start()
        return cached[1]
    with lock:
        with _cache_lock:
            cached = _cache.get(key)
        if cached and (not refresh or time.monotonic() - cached[0] < 1.0):
            return cached[1]
        entry = _READERS[harness_id]() if machine is None else _read_there(harness_id, machine)
        read_at = time.monotonic()
        if entry.get("installed") and not entry.get("models") or machine is not None and not entry.get("installed"):
            # A reading that found no models is tried again soon; so is one of a machine where the
            # agent is missing, or that did not answer: the person is told what to do there.
            read_at -= CACHE_SECONDS - RETRY_SECONDS
        with _cache_lock:
            _cache[key] = (read_at, entry)
        return entry


def check_harness(harness_id: str, machine: Any = None) -> dict:
    """Ask the agent itself how it is now: an ACP agent through its server, any other by reading
    it again. The listed entry, with ``checkError`` when its server did not start."""
    from openprogram.runtime.harnesses.acp import agents, client
    if harness_id not in _READERS:
        _read_added_agents()
    if harness_id not in _READERS:
        return {}
    if machine is not None:
        from openprogram.runtime.harnesses.machine import tools
        try:
            tools(machine, older=0.0)  # installed since
        except ConnectionError:
            pass  # the reading below says so
        error = client.check(harness_id, machine).get("error") if agents.on_machine(harness_id) else None
    else:
        _look_again(harness_id)
        error = client.check(harness_id).get("error") if agents.find(harness_id) else None
    key = _cache_key(harness_id, machine)
    with _cache_lock:
        kept = _cache.get(key)
        if kept is not None:  # asked for now: a reading of the last second does not stand
            _cache[key] = (kept[0] - CACHE_SECONDS, kept[1])
    entry = read_harness(harness_id, refresh=True, machine=machine)
    return {**entry, **({"checkError": error} if error else {})}


def read_listing_again(harness_id: str) -> None:
    """Read the harness again now; one read in the last second stands."""
    _read_harness(harness_id, refresh=True)


def _kept_readings(provider: str, machine: Any = None) -> list[dict]:
    """The kept readings of the harness behind ``provider``: that of ``machine``, else this
    computer's before those of other machines."""
    with _cache_lock:
        kept = [(key, cached[1]) for key, cached in _cache.items() if cached[1].get("provider") == provider]
    if machine is not None:
        return [entry for key, entry in kept if key == _cache_key(str(entry.get("id")), machine)]
    kept.sort(key=lambda row: ("#" in row[0], not row[1].get("installed")))
    return [entry for _key, entry in kept]


def harness_model(provider: str, model_id: Optional[str], machine: Any = None) -> Optional[dict]:
    """The listed model ``model_id`` of the harness behind ``provider`` (cached reading only)."""
    for entry in _kept_readings(provider, machine):
        models = entry.get("models") or []
        for model in models:
            if model.get("id") == model_id:
                return model
        alias = listed_alias(models, model_id)
        if alias is not None:
            return alias
    return None


def listed_alias(models: list[dict], model_id: Optional[str]) -> Optional[dict]:
    """The listed model a full id belongs to: Claude Code lists ``opus``, a transcript says ``claude-opus-5-5``."""
    tokens = set(str(model_id or "").lower().replace("[", "-").replace("]", "-").split("-"))
    found = [m for m in models if str(m.get("id") or "").lower() in tokens]
    return found[0] if len(found) == 1 else None


def cached_harness(provider: str, machine: Any = None) -> Optional[dict]:
    """The kept reading of the harness behind ``provider``, without reading it."""
    kept = _kept_readings(provider, machine)
    return next((entry for entry in kept if entry.get("installed")), kept[0] if kept else None)


def warm(provider: str) -> None:
    """Read the harness behind ``provider`` in the background."""
    from openprogram.runtime.harnesses import HARNESS_IDS

    def read_then_tell(harness_id: str) -> None:
        read_harness(harness_id)
        # A conversation asked before the reading sees its model's efforts now.
        # emit_ws_frame swallows and logs its own failures.
        from openprogram.runtime.events import emit_ws_frame
        emit_ws_frame({"type": "agent_settings_changed", "data": {}})

    for harness_id in tuple(_READERS):
        if harness_id == HARNESS_IDS.get(provider):
            threading.Thread(target=read_then_tell, args=(harness_id,), daemon=True,
                             name=f"harness-read-{harness_id}").start()


def warm_all() -> None:
    """Read every harness in the background, as the Worker starts."""
    _read_added_agents()
    for harness_id in tuple(_READERS):
        threading.Thread(target=read_harness, args=(harness_id,), daemon=True,
                         name=f"harness-read-{harness_id}").start()


def update_harness(harness_id: str) -> dict:
    """Update the harness with the installer it came from, then read it again."""
    if harness_id != "codex":
        return {"ok": False, "error": "unknown_harness"}
    from openprogram.runtime.harnesses.codex.client import binary_path
    from openprogram.runtime.harnesses.codex.maintenance import run_update
    binary = binary_path()
    if binary is None:
        return {"ok": False, "error": "not_installed"}
    result = run_update(binary)
    result["harness"] = read_harness(harness_id, refresh=True)
    return result


def forget() -> None:
    from openprogram.runtime.harnesses.claude_code import account
    account.forget()
    with _cache_lock:
        _cache.clear()
