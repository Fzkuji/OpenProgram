"""Manager for the set of MCP servers attached to this worker.

Holds the process-wide map of live :class:`~.client.MCPClient`
instances and the per-server set of AgentTool names that came from
each.

Two lifecycle entry points:

  * :func:`load_mcp_servers` — called once at worker startup. Reads
    ``mcp_servers.json``, makes one :class:`~.client.MCPClient` per
    enabled server, registers each remote tool. A local server whose
    tools are known from an earlier run (:mod:`.tool_cache`) is listed
    in standby: it starts at its first request.
  * :func:`shutdown_mcp_servers` — worker shutdown.

Plus runtime mutations (driven by the webui / CLI / TUI management
endpoints):

  * :func:`add_server` — spawn a new server from a fresh config
  * :func:`remove_server` — stop + unregister
  * :func:`restart_server` — stop, re-load config from disk, spawn
"""
from __future__ import annotations

import asyncio
import logging
import threading
from typing import Any, Awaitable, Callable, Optional

from openprogram.host._platform.changes import publish, signal
from openprogram.runtime import program_host

from . import background, tool_cache
from .adapter import register_remote_tool
from .client import MCPClient, available
from .config import LOCAL, MCPServerConfig, load_configs, mask_secret_map
from .disclosure import shown_address, shown_argument
from .oauth_flow import unattended
from .scope import shown_projects
from .token_storage import FileTokenStorage, sign_in_identity

_log = logging.getLogger(__name__)

#: A server was added, removed, connected, dropped or failed (key: its
#: name); the MCP page reads ``server_status`` again. The client signals its
#: own connection changes (client.py).
publish("mcp")


# Module-level state — single set of MCP clients per process.
_clients: dict[str, MCPClient] = {}
# Per-server registered AgentTool names — needed to unregister
# precisely when a server is removed or restarted.
_registered_tool_names: dict[str, list[str]] = {}
#: Held while a server's tools are registered or removed: the routes that
#: approve a pin do it in a thread, a new connection does it on the loop.
_tools_lock = threading.RLock()
# Servers taken out of ``_clients`` whose process or connection has not ended
# yet, by name: the next one of the name starts after them.
_ending: dict[str, set[asyncio.Task]] = {}
_loaded = False
_loaded_lock = threading.Lock()
_lifecycle_lock: asyncio.Lock | None = None
_lifecycle_lock_loop: asyncio.AbstractEventLoop | None = None
_lifecycle_gen = 0


def _get_lifecycle_lock() -> asyncio.Lock:
    global _lifecycle_lock, _lifecycle_lock_loop
    loop = asyncio.get_running_loop()
    with _loaded_lock:
        if _lifecycle_lock is None or _lifecycle_lock_loop is not loop:
            _lifecycle_lock = asyncio.Lock()
            _lifecycle_lock_loop = loop
        return _lifecycle_lock


def get_client(name: str) -> Optional[MCPClient]:
    """Live :class:`MCPClient` for ``name`` or ``None`` if unknown.

    Used by the resource/prompt meta-tools (list_mcp_resources,
    read_mcp_resource, list_mcp_prompts, get_mcp_prompt) to reach the
    persistent session without going through HTTP.
    """
    return _clients.get(name)


def list_clients() -> list[MCPClient]:
    """Snapshot of every loaded MCPClient (ready, broken, or disabled).

    Order matches insertion / config-file order so callers iterating
    across all servers produce stable results.
    """
    return list(_clients.values())


def server_status() -> list[dict[str, Any]]:
    """Diagnostic snapshot for the webui / CLI to render in settings."""
    out: list[dict[str, Any]] = []
    for name, client in list(_clients.items()):
        out.append(_status_dict(name, client))
    return out


def get_server(name: str) -> Optional[dict[str, Any]]:
    """Single-server status snapshot, with full tool schemas (not just
    names). Returns ``None`` if no server with that name is loaded.
    """
    client = _clients.get(name)
    if client is None:
        return None
    snap = _status_dict(name, client)
    snap["tool_schemas"] = [
        {
            "name": t.name,
            "title": getattr(t, "title", None),
            "description": t.description,
            "input_schema": t.inputSchema,
        }
        for t in client.tools
    ]
    return snap


def _status_dict(name: str, client: MCPClient) -> dict[str, Any]:
    cfg = client.config
    out: dict[str, Any] = {
        "name": name,
        "type": cfg.type,
        "enabled": cfg.enabled,
        "timeout_seconds": cfg.timeout_seconds,
        # What is configured, None for the default, and the limit in force.
        "tool_timeout_seconds": cfg.tool_timeout_seconds,
        "call_limit_seconds": cfg.call_limit_seconds,
        "always_load": cfg.always_load,
        "keep_running": cfg.keep_running,
        "projects": shown_projects(cfg),
        # What is configured, None for the default, and the time in force.
        "idle_minutes": cfg.idle_minutes,
        "idle_limit_minutes": cfg.idle_limit_minutes,
        "ready": client.is_ready,
        # Not running, its tools listed: the first request starts it.
        "standby": bool(getattr(client, "standby", False)),
        "error": _public_error_code(client),
        "error_kind": _public_error_kind(client),
        "error_detail": getattr(client, "error_detail", None) if client.error else None,
        "source_catalog_url": cfg.source_catalog_url and shown_address(cfg.source_catalog_url),
        "source_entry_hash": cfg.source_entry_hash,
        "tool_count": len(client.tools),
        "tools": [t.name for t in client.tools],
        "registered_tool_names": list(
            _registered_tool_names.get(name, [])
        ),
    }
    # Masked values only — this dict is what ``GET /api/mcp/servers``
    # and ``GET /api/mcp/servers/{name}`` return, and ``env`` / ``headers``
    # routinely hold API keys. Names stay visible so the UI can show what
    # is configured; values are presence + mask.
    if cfg.type == "local":
        out["command"] = [shown_argument(part) for part in cfg.command]
        out["cwd"] = cfg.cwd
        out["env"] = mask_secret_map(cfg.env)
    else:
        out["url"] = shown_address(cfg.url)
        out["headers"] = mask_secret_map(cfg.headers)
        # ``auth_status`` reports kind + whether a credential is present;
        # the stored bearer / client secret is masked alongside it.
        out["auth"] = {**client.auth_status(),
                       **cfg.to_response_dict()["auth"]}
        # The page to sign in on, for a browser the worker could not open.
        if sign_in_url := getattr(client, "sign_in_url", None):
            out["sign_in_url"] = sign_in_url
    return out


def _public_error_kind(client: MCPClient) -> str | None:
    if not client.error:
        return None
    kind = str(client.error_kind or "fatal").lower()
    if kind == "circuit_open":
        return "transient"
    return kind if kind in {"needs_reauth", "transient", "fatal"} else "fatal"


def _public_error_code(client: MCPClient) -> str | None:
    if not client.error:
        return None
    return "disabled" if client.error == "disabled" else "mcp_server_unavailable"


def _prompt_sync() -> Callable[[list[MCPClient]], Awaitable[None]]:
    from openprogram.runtime.commands.registry import sync_mcp_prompts
    return sync_mcp_prompts


async def _sync_prompts() -> None:
    """Offer the servers' prompts as slash commands."""
    try:
        sync = await asyncio.to_thread(_prompt_sync)
        await sync(list_clients())
        for client in list_clients():
            tool_cache.save(client)
    except Exception:
        # Optional: the servers stay usable, only their slash commands are
        # missing until the next sync.
        _log.warning("MCP prompt sync into slash commands failed", exc_info=True)


async def load_mcp_servers() -> None:
    """List every enabled server in ``mcp_servers.json`` and register
    its tools: a local one from its kept tool list, any other by starting
    or connecting it. Idempotent — subsequent calls are no-ops.

    Server failures are non-fatal: a misconfigured or crashing MCP
    server logs a warning and the worker keeps booting. The MCP layer
    is opt-in; the platform stays usable without it.
    """
    global _loaded
    async with _get_lifecycle_lock():
        with _loaded_lock:
            if _loaded:
                return
            _loaded = True
            start_gen = _lifecycle_gen

        attended = unattended.set(True)
        try:
            initial = load_configs(include_disabled=True)
            seen_names: set[str] = set()
            targets: list[MCPServerConfig] = []
            for queued in initial:
                if queued.name in seen_names or queued.name in _clients:
                    continue
                seen_names.add(queued.name)
                targets.append(queued)

            if targets:
                boot_sem = asyncio.Semaphore(6)

                async def _spawn_one(cfg: MCPServerConfig) -> None:
                    async with boot_sem:
                        if _lifecycle_gen != start_gen or cfg.name in _clients:
                            return
                        # Management may delete, disable or replace a server while it
                        # waits its turn: boot what the owner's configuration says now,
                        # never the startup snapshot over it.
                        latest = next((c for c in load_configs(include_disabled=True)
                                       if c.name == cfg.name), None)
                        if latest is None:
                            return
                        await _spawn_and_register(latest, from_cache=True)
                        if _lifecycle_gen != start_gen and cfg.name in _clients:
                            await _stop_and_unregister(cfg.name)

                await asyncio.gather(*(_spawn_one(cfg) for cfg in targets), return_exceptions=True)
        finally:
            unattended.reset(attended)

        if _lifecycle_gen != start_gen:
            return
        await _sync_prompts()
        try:
            await background.resume(get_client)
        except Exception:  # noqa: BLE001 - the servers work without it
            _log.warning("background MCP calls of the last run were not taken up", exc_info=True)


async def shutdown_mcp_servers() -> None:
    """Tear down every server. Safe to call multiple times."""
    global _loaded, _lifecycle_gen
    with _loaded_lock:
        _lifecycle_gen += 1
        _loaded = False
    background.suspend()
    async with _get_lifecycle_lock():
        while _clients or _ending:  # one added during a stop is stopped too
            for name in [*_clients, *_ending]:
                await _stop_and_unregister(name)
        _registered_tool_names.clear()
        with _loaded_lock:
            _loaded = False


async def add_server(cfg: MCPServerConfig, *, from_cache: bool = False, newly_added: bool = False) -> dict[str, Any]:
    """Spawn one new MCP server. Caller is expected to have already
    written the config to disk if it wants the server to come back
    after a worker restart. ``from_cache`` is for a server nobody connects by
    hand (a plugin's): one whose tools are known is listed without starting
    it, and no browser opens for a sign-in. ``newly_added`` is for one the
    user adds at this moment: cancelling its first sign-in
    (:func:`cancel_sign_in`) takes it away again.

    Returns the status dict (success → ``ready=True``, failure →
    ``error`` populated and ``ready=False``). ``KeyError`` when the server
    was removed while it connected.
    """
    attended = unattended.set(from_cache or unattended.get())
    try:
        await _spawn_and_register(cfg, from_cache=from_cache, newly_added=newly_added)
    finally:
        unattended.reset(attended)
    await _sync_prompts()
    return _status_dict(cfg.name, _clients[cfg.name])


async def remove_server(name: str) -> bool:
    """Stop + unregister. Caller handles config-file persistence.

    Returns True if the server existed, False otherwise.
    """
    known = name in _clients
    await _replace(name, None)
    return known


async def _end_calls(client: MCPClient, successor: Optional[MCPServerConfig]) -> None:
    """End the background calls that cannot go on with ``successor``, what the
    server is replaced by. A remote task goes on at its server and is followed
    through the next connection (``background.server_connected``)."""
    if successor is None:
        reason = "the MCP server was removed while this call ran"
    elif not successor.enabled:
        reason = "the MCP server was switched off while this call ran"
    elif client.config.type == LOCAL or successor.type == LOCAL:
        reason = "the MCP server was restarted while this call ran"
    elif client.config.url != successor.url:
        reason = "the address of the MCP server was changed while this call ran"
    else:
        return
    try:
        await background.end_calls(client, reason)
    except Exception:  # noqa: BLE001 - the calls end with the connection
        _log.warning("background calls of server '%s' were not ended", client.config.name, exc_info=True)


async def restart_server(name: str,
                         new_cfg: Optional[MCPServerConfig] = None) -> dict[str, Any]:
    """Stop + respawn one server.

    ``new_cfg`` lets the caller replace the previous config (e.g. the
    user edited it in the UI). If omitted, reuses the existing one, and
    for a server that is configured but not loaded the one on disk.
    ``KeyError`` when the server was removed while it connected, or given
    another configuration than ``new_cfg``.
    """
    cfg = new_cfg or (_clients[name].config if name in _clients else None)
    if cfg is None:
        configured = await asyncio.to_thread(load_configs, include_disabled=True)
        cfg = next((c for c in configured if c.name == name), None)
        if cfg is None:
            raise KeyError(name)
    await _spawn_and_register(cfg)
    await _sync_prompts()
    if new_cfg is not None and _clients[name].config is not new_cfg:
        raise KeyError(name)
    return _status_dict(cfg.name, _clients[cfg.name])


def answer_sign_in(name: str, address: str) -> None:
    """Finish the sign-in ``name`` waits for with the address the user's browser
    ended on. ``KeyError`` for an unknown server, ``ValueError`` with the reason
    when the address is no answer to it."""
    _clients[name].answer_sign_in(address)


async def sign_in_again(name: str) -> dict[str, Any]:
    """Sign in to ``name`` anew, also with another account. The present
    sign-in stays valid until then, also when the server is not connected or
    this is asked again while the new one waits: it is used again when the new
    one is cancelled (:func:`cancel_sign_in`) or refused, and
    ``sign_in_error`` says why, unless the server no longer accepts it.
    ``KeyError`` for an unknown server, and when it was cancelled."""
    client = _clients.get(name)
    storage = FileTokenStorage(name)
    kept = client is not None and (
        client.is_ready or await asyncio.to_thread(lambda: storage.has_tokens() or storage.has_former()))
    if kept:
        await asyncio.to_thread(storage.set_aside, *sign_in_identity(client.config))
    else:
        await asyncio.to_thread(storage.clear)
    status = await restart_server(name, new_cfg=client.config if client is not None else None)
    refused = _clients[name].error_detail
    if not kept or status["ready"] or not refused:
        return status
    attended = unattended.set(True)
    try:
        status = await restart_server(name)
        if status["error_kind"] == "needs_reauth":
            return {**status, "error_detail": refused}
        return {**status, "sign_in_error": refused}
    finally:
        unattended.reset(attended)


def cancels_to_removal(name: str) -> bool:
    """Whether cancelling what ``name`` waits for takes the server away: it was
    added for this connection and was never connected. One with a client the
    user registered stays, since its maker may show the secret only once."""
    client = _clients.get(name)
    if client is None or not client.newly_added or client.is_ready:
        return False
    return not (client.config.oauth and client.config.oauth.client_id)


async def cancel_sign_in(name: str) -> dict[str, Any]:
    """Stop waiting for the connection of ``name``: back to what is configured
    and to the sign-in from before, connected if that needs nobody. ``KeyError`` for an unknown server."""
    client = _clients[name]
    if client.is_ready:
        return _status_dict(name, client)
    configured = await asyncio.to_thread(load_configs, include_disabled=True)
    cfg = next((c for c in configured if c.name == name), None)
    attended = unattended.set(True)
    try:
        return await restart_server(name, new_cfg=cfg or client.config)
    finally:
        unattended.reset(attended)


def _sync_client_tools(name: str, client: MCPClient) -> list[str]:
    """Synchronize registered AgentTool names with ``client.tools`` in place."""
    with _tools_lock:
        if _clients.get(name) is not client:
            return []
        previous = _registered_tool_names.get(name, [])
        updated: list[str] = []
        for tool in client.tools:
            registered = register_remote_tool(client, tool)
            if registered:
                updated.append(registered)
        removed = [tname for tname in previous if tname not in updated]
        if removed:
            host = program_host.host()
            for tname in removed:
                host.unregister(tname, reason=f"MCP server '{name}' removed tool '{tname}'")
        _registered_tool_names[name] = updated
        setattr(client, "_last_synced_generation", getattr(client, "_session_generation", 0))
    client.newly_added = False
    tool_cache.save(client)
    background.server_connected(client)
    return updated


async def _sync_client_prompts(name: str, client: MCPClient) -> None:
    """Re-sync MCP slash commands when a live server reports ``prompts/list_changed``."""
    if _clients.get(name) is not client:
        return
    await _sync_prompts()


def resync_server_tools(name: str) -> list[str]:
    """Re-verify and re-synchronize the registered tools of a server that lists them."""
    client = _clients.get(name)
    if client is None or not available(client):
        return []
    return _sync_client_tools(name, client)


async def _spawn_and_register(cfg: MCPServerConfig, *, from_cache: bool = False, newly_added: bool = False) -> None:
    """Internal helper — spawn + register tools + log."""
    try:
        await _spawn(cfg, from_cache=from_cache, newly_added=newly_added)
    finally:
        signal("mcp", cfg.name)


async def _spawn(cfg: MCPServerConfig, *, from_cache: bool = False, newly_added: bool = False) -> None:
    client = MCPClient(cfg)
    client.newly_added = newly_added
    client.on_tools_changed(lambda _tools, srv=cfg.name, cli=client: _sync_client_tools(srv, cli))
    client.on_prompts_changed(lambda _prompts, srv=cfg.name, cli=client: _sync_client_prompts(srv, cli))
    if not cfg.enabled:
        # Track but don't start, so the UI can flip it back on later.
        client.error = "disabled"
    # Pending clients must remain visible to management and shutdown.
    await _replace(cfg.name, client)
    if not cfg.enabled or _clients.get(cfg.name) is not client:
        return

    if from_cache and cfg.type == LOCAL and not cfg.keep_running:
        known = await asyncio.to_thread(tool_cache.load, cfg)
        if _clients.get(cfg.name) is not client:
            return
        if known is not None:
            client.enter_standby(known.tools, instructions=known.instructions, prompts=known.prompts,
                                 serves_tasks=known.serves_tasks)
            _sync_client_tools(cfg.name, client)
            _log.info("server '%s' listed — %s tool(s); it starts at its first use", cfg.name, len(client.tools))
            return

    try:
        await client.start()
    except Exception as exc:  # noqa: BLE001
        # Only the exception's type: its text can carry the server's URL or env.
        _log.error("server '%s' start failed (%s)", cfg.name, type(exc).__name__)
        client.error = client.error or "mcp_server_unavailable"
    if _clients.get(cfg.name) is not client:
        return

    if client.error:
        if client.error == "mcp_reauthentication_required":
            if getattr(client, "_reauth_known", False):
                _log.info(
                    "server '%s' skipped — requires re-authentication (%s)",
                    cfg.name,
                    client.error_detail or client.error,
                )
            else:
                _log.warning(
                    "server '%s' requires re-authentication (%s)",
                    cfg.name,
                    client.error_detail or client.error,
                )
        else:
            _log.warning("server '%s' unavailable (%s)", cfg.name, client.error)
        _registered_tool_names.setdefault(cfg.name, [])
        return

    cur_gen = getattr(client, "_session_generation", 0)
    if getattr(client, "_last_synced_generation", None) != cur_gen:
        _sync_client_tools(cfg.name, client)

    _log.info("server '%s' ready — %s tool(s)", cfg.name, len(client.tools))


async def end_idle() -> list[str]:
    """Stop the local servers unused for their ``idle_limit_minutes``; their names.

    Their tools stay registered and the next request starts them again. A
    server is stopped on the loop that holds its connection, whichever loop
    this runs on. A remote server costs no process here and stays connected.
    """
    stopped = []
    for name, client in list(_clients.items()):
        if client.config.type != LOCAL or client.config.keep_running:
            continue
        try:
            if await client.rest(client.config.idle_limit_minutes * 60.0):
                stopped.append(name)
        except Exception:  # noqa: BLE001 - one server must not keep the others running
            _log.warning("idle server '%s' was not stopped", name, exc_info=True)
    return stopped


async def _stop_and_unregister(name: str) -> None:
    """Internal helper — stop the server + remove its tools from the shared
    AgentTool registry, when OpenProgram ends: nobody took the server away, so
    its background calls end as ``background.suspend`` leaves them."""
    await _replace(name, None, end_calls=False)


async def _replace(name: str, client: Optional[MCPClient], *, end_calls: bool = True) -> None:
    """Make ``client``, or nothing, the server ``name``, and wait until every
    server that had the name has stopped.

    The entry and its tools change before anything is awaited. A request that
    comes during a stop therefore finds the present server and replaces it in
    turn, and the end of a former one takes nothing away from it. After the
    wait the caller looks whether ``client`` is still the server ``name``.
    """
    with _tools_lock:
        former = _clients.get(name)
        tool_names = _registered_tool_names.pop(name, [])
        if client is None:
            _clients.pop(name, None)
        else:
            _clients[name] = client
            _registered_tool_names[name] = []
        # A conversation that loaded one keeps its definition; a call of it
        # says the server is disconnected (deferred-tools.html).
        for tname in tool_names:
            program_host.host().unregister(tname, reason=f"MCP server '{name}' is disconnected")
    signal("mcp", name)
    if former is not None:
        # A task of its own: it goes on when the request that asked for it is cancelled.
        ending = asyncio.create_task(_end(former, client and client.config, end_calls))
        _ending.setdefault(name, set()).add(ending)
        ending.add_done_callback(lambda task: _ended(name, task))
    while ending_now := _ending.get(name):
        await asyncio.wait(set(ending_now))


async def _end(client: MCPClient, successor: Optional[MCPServerConfig], end_calls: bool) -> None:
    """End a server that was replaced, and first its calls when ``end_calls``."""
    if end_calls:
        await _end_calls(client, successor)
    try:
        await client.stop()
    except Exception:  # noqa: BLE001
        _log.warning("stop '%s' failed", client.config.name, exc_info=True)


def _ended(name: str, task: asyncio.Task) -> None:
    ending = _ending.get(name, set())
    ending.discard(task)
    if not ending:
        _ending.pop(name, None)
