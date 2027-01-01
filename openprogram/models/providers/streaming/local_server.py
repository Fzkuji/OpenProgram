"""Start a local model server a call needs, when the person turned that on.

A request to a local provider (Ollama, LM Studio, vLLM, llama.cpp or a
custom server marked local) whose server is not answering normally fails
with a refused connection. With ``providers.<id>.server.autostart`` set, the
call runs the provider's start command instead, waits until the server
answers its model list, and goes on. Off by default for every provider.

The start command is ``providers.<id>.server.command`` (a list of arguments,
or one string split like a shell would, on Windows by the rules its programs
read a command line by). Without one, Ollama uses
``ollama serve`` and LM Studio ``lms server start`` when that program is on
the ``PATH``; vLLM, llama.cpp and custom servers need theirs set, because
their command names the model to load.

Nothing is ever stopped: a server that already answers is left alone, and
one this started keeps running after the call and after OpenProgram stops,
as if the person had started it. Its output goes to
``logs/local-server-<id>.log``. A start that fails says why and is not
tried again for :data:`RETRY_AFTER_S`, so the retries of one turn do not
each wait out the timeout.

Hermes Agent supervises a llama-server it owns; Pi's llama.cpp router loads
models but leaves starting the server to the person. This is the middle:
the person's own server, started the way they would start it.
"""
from __future__ import annotations

import asyncio
import logging
import os
import shlex
import shutil
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Optional
from urllib.parse import urlsplit

_log = logging.getLogger(__name__)

#: How long a running local server has to answer a probe.
LOCAL_CONNECT_TIMEOUT_S = 0.5
#: Hosts that are this machine; only these are probed or started.
LOOPBACK = frozenset({"localhost", "127.0.0.1", "::1", "[::1]"})
#: How long a started server has to answer.
READY_TIMEOUT_S = 45.0
#: How often a starting server is asked.
POLL_S = 0.25
#: How long a failed start is reported again without another try.
RETRY_AFTER_S = 60.0

#: Commands that start a provider's server, used when the program is found.
DEFAULT_COMMANDS: dict[str, tuple[str, ...]] = {
    "ollama": ("ollama", "serve"),
    "lmstudio": ("lms", "server", "start"),
}


class LocalServerStartError(RuntimeError):
    """The local server was not running and could not be started."""


_locks: dict[str, threading.Lock] = {}
_locks_guard = threading.Lock()
#: base URL -> (when it failed, the message).
_failed: dict[str, tuple[float, str]] = {}
#: base URL -> (probed at, answered); every probe is remembered for ``max_age`` readers.
_seen: dict[str, tuple[float, bool]] = {}
#: Servers started here, kept so their exit is collected.
_started: dict[str, subprocess.Popen] = {}


def _lock_for(base_url: str) -> threading.Lock:
    with _locks_guard:
        return _locks.setdefault(base_url, threading.Lock())


def default_command(provider_id: str) -> Optional[list[str]]:
    """The built-in start command of ``provider_id`` when its program is found."""
    command = DEFAULT_COMMANDS.get(provider_id)
    if command is None:
        return None
    found = shutil.which(command[0])
    return [found, *command[1:]] if found else None


def _command_of(value: Any) -> Optional[list[str]]:
    if isinstance(value, str) and value.strip():
        from openprogram.host._platform.terminal import split_command

        return split_command(value)
    if isinstance(value, (list, tuple)) and value and all(isinstance(part, str) and part for part in value):
        return list(value)
    return None


def server_settings(provider_id: str) -> tuple[bool, Optional[list[str]]]:
    """``(autostart, command)`` of ``provider_id``; the command may be the default."""
    from ..settings.config_read import read_providers_config

    server = (read_providers_config().get(provider_id) or {}).get("server")
    server = server if isinstance(server, dict) else {}
    command = _command_of(server.get("command")) or default_command(provider_id)
    return server.get("autostart") is True, command


def _label(provider_id: str) -> str:
    from ..catalog.local import LOCAL_PROVIDERS

    return LOCAL_PROVIDERS.get(provider_id, (provider_id, 0))[0]


def _log_path(provider_id: str) -> Path:
    from openprogram.state.paths import get_logs_dir

    folder = get_logs_dir()
    folder.mkdir(parents=True, exist_ok=True)
    return folder / f"local-server-{provider_id}.log"


def _tail(path: Path, lines: int = 5) -> str:
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    return "\n".join(text.strip().splitlines()[-lines:])


def is_loopback_url(url: Optional[str]) -> bool:
    """Whether ``url`` targets a loopback address on this machine."""
    if not url:
        return False
    return (urlsplit(url).hostname or "").lower() in LOOPBACK


def local_base_url(provider_id: str) -> str:
    """The configured address of a local provider, else its default port here."""
    try:
        from ..settings.storage import _resolve_base_url
        base = _resolve_base_url(provider_id)
    except Exception:
        base = None
    if base:
        return base
    from ..catalog.local import LOCAL_PROVIDERS
    port = LOCAL_PROVIDERS.get(provider_id, ("", 8000))[1]
    return f"http://127.0.0.1:{port}/v1"


def local_server_running(provider_id: str, base_url: Optional[str] = None, *,
                         max_age: float = 0.0) -> Optional[bool]:
    """Whether the local server answers its model list at all (any HTTP status);
    ``None`` for an address off this machine, which is not probed.

    The request goes through the managed client with the owner exception for
    the configured address, as the key check's ``GET /models`` does, without
    a key. With ``max_age`` a probe younger than that many seconds is reused,
    so a reader that runs on every picker open probes a local server at most
    once per ``max_age``.
    """
    base = base_url or local_base_url(provider_id)
    if not is_loopback_url(base):
        return None
    seen = _seen.get(base)
    if max_age > 0 and seen is not None and time.time() - seen[0] < max_age:
        return seen[1]
    from openprogram.host.security import safe_http
    from openprogram.host.security.url_policy import OwnerURLException, normalize_origin
    from ..catalog.metadata import default_api_for

    consumer = "webui.model_listing.configured"
    probe_path = "/v1/models" if default_api_for(provider_id) == "anthropic-messages" else "/models"
    try:
        client = safe_http.configured_safe_client(
            consumer, base, owner_exception=OwnerURLException(consumer=consumer, origin=normalize_origin(base)),
        )
        with client:
            client.get(base.rstrip("/") + probe_path, timeout=LOCAL_CONNECT_TIMEOUT_S)
        answered = True
    except Exception:
        answered = False
    _seen[base] = (time.time(), answered)
    return answered


def _running(provider_id: str, base_url: str, *, max_age: float = 0.0) -> Optional[bool]:
    return local_server_running(provider_id, base_url, max_age=max_age)


def _start(provider_id: str, base_url: str, command: list[str]) -> None:
    from openprogram.host._platform.process_ownership import process_tree_popen_kwargs
    from openprogram.host._platform.terminal import executable_cmd

    label = _label(provider_id)
    log_path = _log_path(provider_id)
    try:
        with open(log_path, "ab") as log:
            log.write(f"\n--- {time.strftime('%Y-%m-%d %H:%M:%S')} {shlex.join(command)}\n".encode())
            log.flush()
            process = subprocess.Popen(
                # npx, uvx and other launchers are .cmd files on Windows.
                executable_cmd(command) if os.name == "nt" else command,
                stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                # Its own session: the server outlives this worker, like one
                # started from a terminal.
                **process_tree_popen_kwargs(),
            )
    except OSError as exc:
        raise LocalServerStartError(
            f"{label} is not running at {base_url} and its start command "
            f"`{shlex.join(command)}` could not run: {exc.strerror or exc}."
        ) from exc
    _started[provider_id] = process
    threading.Thread(target=process.wait, daemon=True, name=f"local-server-{provider_id}").start()
    deadline = time.monotonic() + READY_TIMEOUT_S
    while time.monotonic() < deadline:
        if _running(provider_id, base_url):
            _log.info("started %s with %s", label, shlex.join(command))
            return
        code = process.poll()
        # A launcher such as ``lms server start`` exits 0 once the server is up
        # in the background; only a failing exit ends the wait early.
        if code not in (None, 0):
            tail = _tail(log_path)
            raise LocalServerStartError(
                f"{label} is not running at {base_url}; `{shlex.join(command)}` exited with code {code}."
                + (f"\n{tail}" if tail else "") + f"\nFull output: {log_path}"
            )
        time.sleep(POLL_S)
    raise LocalServerStartError(
        f"{label} did not answer at {base_url} within {READY_TIMEOUT_S:.0f} s of "
        f"`{shlex.join(command)}`; it may still be starting. Its output: {log_path}"
    )


def ensure_running_blocking(provider_id: str, base_url: str) -> bool:
    """Start the server at ``base_url`` when it is needed and allowed.

    Returns True when this call started it. Raises
    :class:`LocalServerStartError` when it is down, autostart is on, and it
    could not be started."""
    autostart, command = server_settings(provider_id)
    if not autostart:
        return False
    running = _running(provider_id, base_url, max_age=2.0)
    if running is None or running:
        return False  # off this machine, or already up
    with _lock_for(base_url):
        if _running(provider_id, base_url):
            return False  # another call started it while this one waited
        failed = _failed.get(base_url)
        if failed is not None and time.monotonic() - failed[0] < RETRY_AFTER_S:
            raise LocalServerStartError(failed[1])
        if not command:
            message = (
                f"{_label(provider_id)} is not running at {base_url}, and it has no start command. "
                f"Set providers.{provider_id}.server.command, or start the server yourself."
            )
            _failed[base_url] = (time.monotonic(), message)
            raise LocalServerStartError(message)
        try:
            _start(provider_id, base_url, command)
        except LocalServerStartError as exc:
            _failed[base_url] = (time.monotonic(), str(exc))
            raise
        _failed.pop(base_url, None)
        return True


def needs_check(model) -> bool:
    """Whether ``model`` is on a local provider with autostart on (cheap)."""
    provider_id = getattr(model, "provider", "") or ""
    from ..catalog.local import is_local_provider

    if not provider_id or not is_local_provider(provider_id):
        return False
    from ..settings.config_read import read_providers_config

    server = (read_providers_config().get(provider_id) or {}).get("server")
    return isinstance(server, dict) and server.get("autostart") is True


async def ensure_running(model) -> None:
    """Before a request: start ``model``'s local server if it needs starting."""
    if not needs_check(model):
        return
    base_url = getattr(model, "base_url", "") or local_base_url(model.provider)
    await asyncio.to_thread(ensure_running_blocking, model.provider, base_url)


def forget_failures() -> None:
    """Allow an immediate new try (after a settings change, and in tests)."""
    _failed.clear()


__all__ = [
    "DEFAULT_COMMANDS",
    "LocalServerStartError",
    "READY_TIMEOUT_S",
    "default_command",
    "ensure_running",
    "ensure_running_blocking",
    "forget_failures",
    "needs_check",
    "server_settings",
]
