"""Hermes Agent in its ACP mode (``hermes acp``): one process per conversation.

``hermes acp`` is the Agent Client Protocol server Hermes documents for
editors (user-guide/features/acp): newline-delimited JSON-RPC 2.0 on stdio,
the line protocol DeepSeek Harness's ACP server speaks, so that client's
``AcpServer`` and the Codex client's process pool are reused. Its sessions
are Hermes's own, saved in ``~/.hermes/state.db`` (``$HERMES_HOME``) with
its terminal's and reopened with ``session/load``; ``session/new`` and
``session/load`` answer with the models of the providers signed in to Hermes
(``models.availableModels``, ids like ``openrouter:z-ai/glm-5.1``), and
``session/set_model`` picks one for the session. Nothing else lists its
models, so the listing offers Hermes's own default until a turn has seen
them, and keeps them since.

Hermes signs in to its providers with its own setup (``hermes model``,
``~/.hermes/.env``, ``config.yaml``); none of its credentials is read here.
"""
from __future__ import annotations

import json
import logging
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Optional

from openprogram.runtime.harnesses.codex.client import AppServerError, ProcessPool
from openprogram.runtime.harnesses.deepseek.client import AcpServer

_log = logging.getLogger(__name__)

#: How long a lookup that found no ``hermes`` is kept.
_MISSING_SECONDS = 300.0


# -- the program ------------------------------------------------------------

def _login_shell_which(name: str) -> Optional[str]:
    """``command -v name`` in the person's login shell: an app started from the Dock gets a short PATH."""
    shell = os.environ.get("SHELL")
    if sys.platform == "win32" or not shell:
        return None
    try:
        out = subprocess.run([shell, "-lic", f"command -v {name}"], capture_output=True, text=True,
                             timeout=10, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired):
        return None
    for line in reversed((out.stdout or "").strip().splitlines()):
        line = line.strip()
        if line.startswith("/") and os.access(line, os.X_OK):
            return line
    return None


_found: dict[str, tuple[Optional[str], float]] = {}


def _which(name: str) -> Optional[str]:
    """``name`` on PATH or in the login shell; a miss is looked for again after a while."""
    path, at = _found.get(name, (None, 0.0))
    if path and Path(path).is_file():
        return path
    if name in _found and path is None and time.monotonic() - at < _MISSING_SECONDS:
        return None
    path = shutil.which(name) or _login_shell_which(name)
    _found[name] = (path, time.monotonic())
    return path


def binary_path() -> Optional[str]:
    """The ``hermes`` the person installed: ``HERMES_BINARY``, else ``hermes`` on PATH
    or in their login shell."""
    configured = os.environ.get("HERMES_BINARY")
    if configured:
        return configured if Path(configured).is_file() else None
    return _which("hermes")


def hermes_home() -> Path:
    """Hermes's folder: ``$HERMES_HOME``, else ``~/.hermes``."""
    return Path(os.environ.get("HERMES_HOME") or Path.home() / ".hermes").expanduser()


def state_db() -> Path:
    """The store Hermes keeps its sessions in, those of its ACP server too."""
    return hermes_home() / "state.db"


def configured() -> bool:
    """Whether Hermes was set up (``hermes setup`` or ``hermes model`` wrote its config or keys).
    Which provider it signs in to is its own; no credential is read."""
    home = hermes_home()
    return any((home / name).is_file() for name in ("config.yaml", ".env", "auth.json"))


def _path_env(binary: str) -> dict[str, str]:
    """A PATH that holds the launcher's folder (its virtualenv's tools are beside it)."""
    folder = str(Path(binary).parent)
    current = os.environ.get("PATH", "")
    return {} if folder in current.split(os.pathsep) else {"PATH": os.pathsep.join([folder, current])}


_versions: dict[tuple[str, float], str] = {}


def binary_version(binary: str) -> str:
    """The installed version: ``hermes --version``, kept until the launcher changes."""
    try:
        real = Path(binary).resolve()
        key = (str(real), real.stat().st_mtime)
    except OSError:
        return ""
    if key in _versions:
        return _versions[key]
    try:
        out = subprocess.run([binary, "--version"], capture_output=True, text=True, timeout=30,
                             stdin=subprocess.DEVNULL, env={**os.environ, **_path_env(binary)}).stdout
        match = re.search(r"\d+\.\d+\.\d+\S*", out or "")
        version = match.group(0) if match else ""
    except (OSError, subprocess.SubprocessError):
        version = ""
    _versions[key] = version
    return version


# -- the ACP server ---------------------------------------------------------

class HermesAcpServer(AcpServer):
    """``hermes acp``."""

    label = "Hermes"
    thread_name = "hermes-acp"
    version = ""

    def _initialized(self, answer: dict) -> None:
        self.version = str((answer.get("agentInfo") or {}).get("version") or "")


def start_acp_server(extra_args: Optional[list[str]] = None, env: Optional[dict[str, str]] = None) -> HermesAcpServer:
    binary = binary_path()
    if binary is None:
        raise AppServerError("Hermes is not installed on this computer.")
    server = HermesAcpServer([binary, "acp", *(extra_args or [])], env={**_path_env(binary), **(env or {})})
    try:
        server.start()
    except (AppServerError, OSError) as exc:
        tail = server.stderr_tail().splitlines()[-1:] if server.stderr_tail() else []
        server.kill()
        raise AppServerError(f"Hermes did not start: {tail[0] if tail else exc}") from exc
    return server


_pool: Optional[ProcessPool] = None


def pool() -> ProcessPool:
    global _pool
    if _pool is None:
        # Closed when its turn ends, like the other harnesses: the person's own
        # ``hermes`` can then go on with the session, and no process idles.
        _pool = ProcessPool(starter=start_acp_server, idle_seconds=0)
        import atexit
        atexit.register(_pool.close_all)
    return _pool


# -- models -----------------------------------------------------------------

#: What the listing offers before any turn has seen Hermes's models: its own choice.
DEFAULT_MODEL = {"id": "default", "label": "Default", "default": True, "efforts": [], "default_effort": None,
                 "images": True, "personality": False}


def options_of(answer: Optional[dict]) -> list:
    """A session's models (``models`` in ``session/new``'s answer) as one ACP select option."""
    models = (answer or {}).get("models") if isinstance(answer, dict) else None
    if not isinstance(models, dict):
        return []
    rows = [{"value": str(m["modelId"]), "name": str(m.get("name") or m["modelId"])}
            for m in models.get("availableModels") or [] if isinstance(m, dict) and m.get("modelId")]
    if not rows:
        return []
    return [{"id": "model", "currentValue": models.get("currentModelId"), "options": rows}]


def model_id(value: str) -> str:
    return str(value)


def option_value(model: str) -> str:
    return model


def read_options(options: list) -> tuple[list[dict], list[str], Optional[str]]:
    """The models a session offers; Hermes takes no effort level over ACP."""
    models: list[dict] = []
    for option in options or []:
        if isinstance(option, dict) and option.get("id") == "model":
            current = option.get("currentValue")
            for row in option.get("options") or []:
                if isinstance(row, dict) and row.get("value"):
                    models.append({**DEFAULT_MODEL, "id": str(row["value"]),
                                   "label": str(row.get("name") or row["value"]),
                                   "default": row["value"] == current})
    return models, [], None


def _cache_file(name: str) -> Path:
    """A file of Hermes's own in OpenProgram's cache (``cache/hermes``)."""
    try:
        from openprogram.state.paths import get_state_dir
        root = Path(get_state_dir())
    except Exception:  # noqa: BLE001
        import tempfile
        root = Path(tempfile.gettempdir())
    folder = root / "cache" / "hermes"
    folder.mkdir(parents=True, exist_ok=True)
    return folder / name


_models_lock = threading.Lock()


def save_options(options: list) -> None:
    """Keep the models a turn's session offered, for the listing after a restart too."""
    if not options:
        return
    with _models_lock:
        try:
            _cache_file("models.json").write_text(json.dumps(options), encoding="utf-8")
        except OSError:
            _log.debug("Hermes models not saved", exc_info=True)


def saved_options() -> list:
    with _models_lock:
        try:
            data = json.loads(_cache_file("models.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return []
    return data if isinstance(data, list) else []


def read_hermes(seen: Optional[list] = None) -> dict[str, Any]:
    """What Hermes on this computer is (``GET /api/harnesses``): installed, version, set up
    and models. ``seen`` is the options a live session last offered.

    Read without opening a session: one would start its MCP servers. The version is
    ``hermes --version``; the models a turn here last saw (kept across restarts), else
    Hermes's own default."""
    entry: dict[str, Any] = {
        "id": "hermes", "provider": "hermes-harness", "label": "Hermes",
        "installed": False, "version": "", "signedIn": False, "models": [],
        "agents": [{"id": "default", "label": "Default", "kind": "default", "default": True}],
    }
    binary = binary_path()
    if binary is None:
        return entry
    entry["installed"] = True
    entry["version"] = binary_version(binary)
    entry["signedIn"] = configured()
    entry["models"] = read_options(seen or saved_options())[0] or [dict(DEFAULT_MODEL)]
    return entry
