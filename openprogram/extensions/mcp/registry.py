"""Manager for the set of MCP servers attached to this worker.

Holds the process-wide map of live :class:`~.client.MCPClient`
instances and the per-server set of AgentTool names that came from
each.

Two lifecycle entry points:

  * :func:`load_mcp_servers` — called once at worker startup. Reads
    ``mcp_servers.json``, spawns one :class:`~.client.MCPClient` per
    enabled server, registers each remote tool.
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
import time
from typing import Any, Awaitable, Callable, Optional

from openprogram.host._platform.changes import publish, signal
from openprogram.runtime import program_host

from .adapter import register_remote_tool
from .client import MCPClient
from .config import MCPServerConfig, load_configs, mask_secret_map
from .disclosure import shown_address, shown_argument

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
        "ready": client.is_ready,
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
    except Exception:
        # Optional: the servers stay usable, only their slash commands are
        # missing until the next sync.
        _log.warning("MCP prompt sync into slash commands failed", exc_info=True)


async def load_mcp_servers() -> None:
    """Spawn every enabled server in ``mcp_servers.json`` and register
    its tools. Idempotent — subsequent calls are no-ops.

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

        from .oauth_flow import unattended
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
                        await _spawn_and_register(latest)
                        if _lifecycle_gen != start_gen and cfg.name in _clients:
                            await _stop_and_unregister(cfg.name)

                await asyncio.gather(*(_spawn_one(cfg) for cfg in targets), return_exceptions=True)
        finally:
            unattended.reset(attended)

        if _lifecycle_gen != start_gen:
            return
        await _sync_prompts()


async def shutdown_mcp_servers() -> None:
    """Tear down every server. Safe to call multiple times."""
    global _loaded, _lifecycle_gen
    with _loaded_lock:
        _lifecycle_gen += 1
        _loaded = False
    async with _get_lifecycle_lock():
        for name in list(_clients.keys()):
            await _stop_and_unregister(name)
        _clients.clear()
        _registered_tool_names.clear()
        with _loaded_lock:
            _loaded = False


async def add_server(cfg: MCPServerConfig) -> dict[str, Any]:
    """Spawn one new MCP server. Caller is expected to have already
    written the config to disk if it wants the server to come back
    after a worker restart.

    Returns the status dict (success → ``ready=True``, failure →
    ``error`` populated and ``ready=False``). ``KeyError`` when the server
    was removed while it connected.
    """
    if cfg.name in _clients:
        await _stop_and_unregister(cfg.name)
    await _spawn_and_register(cfg)
    await _sync_prompts()
    return _status_dict(cfg.name, _clients[cfg.name])


async def remove_server(name: str) -> bool:
    """Stop + unregister. Caller handles config-file persistence.

    Returns True if the server existed, False otherwise.
    """
    if name not in _clients:
        return False
    await _stop_and_unregister(name)
    return True


async def restart_server(name: str,
                         new_cfg: Optional[MCPServerConfig] = None) -> dict[str, Any]:
    """Stop + respawn one server.

    ``new_cfg`` lets the caller replace the previous config (e.g. the
    user edited it in the UI). If omitted, reuses the existing one, and
    for a server that is configured but not loaded the one on disk.
    """
    cfg = new_cfg or (_clients[name].config if name in _clients else None)
    if cfg is None:
        configured = await asyncio.to_thread(load_configs, include_disabled=True)
        cfg = next((c for c in configured if c.name == name), None)
        if cfg is None:
            raise KeyError(name)
    if name in _clients:
        await _stop_and_unregister(name)
    await _spawn_and_register(cfg)
    await _sync_prompts()
    return _status_dict(cfg.name, _clients[cfg.name])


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
        return updated


def resync_server_tools(name: str) -> list[str]:
    """Re-verify and re-synchronize live registered tools for a connected MCP server."""
    client = _clients.get(name)
    if client is None or not client.is_ready:
        return []
    return _sync_client_tools(name, client)


async def _spawn_and_register(cfg: MCPServerConfig) -> None:
    """Internal helper — spawn + register tools + log."""
    try:
        await _spawn(cfg)
    finally:
        signal("mcp", cfg.name)


async def _spawn(cfg: MCPServerConfig) -> None:
    client = MCPClient(cfg)
    # Pending clients must remain visible to management and shutdown.
    _clients[cfg.name] = client
    _registered_tool_names.setdefault(cfg.name, [])
    client.on_tools_changed(lambda _tools, srv=cfg.name, cli=client: _sync_client_tools(srv, cli))
    if not cfg.enabled:
        # Track but don't start, so the UI can flip it back on later.
        client.error = "disabled"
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
        _log.warning("server '%s' unavailable (%s)", cfg.name, client.error)
        _registered_tool_names.setdefault(cfg.name, [])
        return

    cur_gen = getattr(client, "_session_generation", 0)
    if getattr(client, "_last_synced_generation", None) != cur_gen:
        _sync_client_tools(cfg.name, client)

    _log.info("server '%s' ready — %s tool(s)", cfg.name, len(client.tools))


async def disconnect_idle_servers(max_idle_s: float) -> list[str]:
    """Stop and unregister ready MCP servers idle for at least ``max_idle_s``."""
    cutoff = max(0.0, float(max_idle_s))
    now = time.monotonic()
    idle_names = [
        name
        for name, client in list(_clients.items())
        if client.is_ready
        and getattr(client, "_inflight_calls", 0) == 0
        and (now - client.last_used_at) >= cutoff
    ]
    for name in idle_names:
        await _stop_and_unregister(name)
    return idle_names


async def _stop_and_unregister(name: str) -> None:
    """Internal helper — stop the server + remove its tools from the
    shared AgentTool registry."""
    client = _clients.pop(name, None)
    if client is not None:
        try:
            await client.stop()
        except Exception:  # noqa: BLE001
            _log.warning("stop '%s' failed", name, exc_info=True)
    with _tools_lock:
        tool_names = _registered_tool_names.pop(name, [])
    signal("mcp", name)
    if tool_names:
        # A conversation that loaded one keeps its definition; a call of it
        # says the server is disconnected (deferred-tools.html).
        for tname in tool_names:
            program_host.host().unregister(tname, reason=f"MCP server '{name}' is disconnected")
