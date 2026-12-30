"""Standalone MCP client connections for scripts using ``openprogram.mcp``.

Provides :func:`connect` (sync context manager) and :func:`connect_async`
(async context manager) to open MCP servers, expose their model-visible tools
as ``AgentTool`` instances without mutating the worker-global tool registry,
and cleanly close all connections and stdio subprocesses on exit.

A server is named one of four ways:

- a name configured in ``mcp_servers.json`` (``"github"``);
- a URL, for a remote server over streamable HTTP (``"https://mcp.example.com/mcp"``);
- a command, as a list, for a local server over stdio
  (``["npx", "-y", "@modelcontextprotocol/server-filesystem", "/tmp"]``);
- a dict in the shape of a ``mcp_servers.json`` entry, or of the common
  ``{"command": ..., "args": [...], "env": {...}}`` form; an optional
  ``"name"`` names its tools' server.

A server given by URL, command or dict is used for this connection only:
nothing is written to the configuration, and its tools are scanned for
injected instructions but not pinned in the owner's supply-chain record.
"""
from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable, Iterable, Iterator, Sequence
from contextlib import asynccontextmanager, contextmanager
from dataclasses import replace
import fnmatch
import inspect
import logging
import os
import threading
from typing import Any, Mapping, Union
from urllib.parse import urlsplit
import warnings

from openprogram.models.providers.types import AgentTool
from openprogram.runtime.execution.run_control import wakeups

from . import config, oauth_flow
from .adapter import build_remote_tool
from .client import MCPClient, _supervisor_error
from .token_storage import FileTokenStorage

_log = logging.getLogger(__name__)

_DEFAULT_TIMEOUT = 30
_MAX_TOOLS_WARNING_THRESHOLD = 30


ServerSpec = Union[str, Sequence[str], Mapping[str, Any], config.MCPServerConfig]


def _adhoc_name(base: str, taken: set[str]) -> str:
    stem = "".join(ch if ch.isalnum() or ch in "-_" else "-" for ch in base).strip("-") or "server"
    name, n = stem, 2
    while name in taken:
        name, n = f"{stem}-{n}", n + 1
    return name


def _adhoc_entry(server: Any) -> tuple[str, dict[str, Any]] | None:
    """``(name hint, mcp_servers.json entry)`` for a server not named by config; None for a name."""
    if isinstance(server, str):
        text = server.strip()
        if text.startswith(("http://", "https://")):
            return urlsplit(text).hostname or "remote", {"type": config.HTTP, "url": text}
        return None
    if isinstance(server, Mapping):
        entry = {str(k): v for k, v in server.items()}
        hint = entry.pop("name", None)
        command = entry.get("command")
        if isinstance(command, str):
            args = entry.pop("args", None) or []
            if not isinstance(args, (list, tuple)):
                raise ValueError(f"MCP server args must be a list; got {args!r}")
            entry["command"] = [command, *args]
        if "type" not in entry:
            entry["type"] = config.HTTP if entry.get("url") else config.LOCAL
        if not hint:
            hint = (urlsplit(str(entry.get("url"))).hostname if entry.get("url")
                    else os.path.basename(str((entry.get("command") or ["server"])[0])))
        return str(hint), entry
    if isinstance(server, (list, tuple)) and server and all(isinstance(p, str) for p in server):
        return os.path.basename(server[0]), {"type": config.LOCAL, "command": list(server)}
    raise ValueError(
        f"Invalid MCP server {server!r}: give a configured name, a URL, a command list, "
        "or a dict like a mcp_servers.json entry."
    )


def _normalize_servers(servers: tuple[Any, ...]) -> list[str | config.MCPServerConfig]:
    """Each server as a configured name, or as the config of a server given inline."""
    if not servers:
        raise ValueError(
            "connect() requires at least one server; passing no servers is not allowed."
        )
    normalized: list[str | config.MCPServerConfig] = []
    taken: set[str] = set()
    for server in servers:
        if isinstance(server, config.MCPServerConfig):
            if server.name not in taken:
                taken.add(server.name)
                normalized.append(server)
            continue
        adhoc = _adhoc_entry(server)
        if adhoc is None:
            if not server.strip():
                raise ValueError(f"Invalid MCP server name: {server!r}")
            name = server.strip()
            if name not in taken:
                taken.add(name)
                normalized.append(name)
            continue
        hint, entry = adhoc
        name = _adhoc_name(hint, taken)
        cfg = config.parse_entry(name, entry)
        if cfg is None:
            raise ValueError(
                f"Invalid MCP server {server!r}: a local server needs a non-empty command, "
                "a remote one a url, and type is one of local, http, sse."
            )
        taken.add(name)
        normalized.append(cfg)
    return normalized


def _normalize_patterns(
    value: str | Iterable[str] | None,
    *,
    param_name: str,
) -> list[str] | None:
    if value is None:
        return None
    if isinstance(value, str):
        return [value]
    if isinstance(value, (bytes, bytearray)) or not isinstance(value, Iterable):
        raise TypeError(
            f"{param_name!r} must be a str, a sequence of str patterns, or None; "
            f"got {type(value).__name__}"
        )
    patterns: list[str] = []
    for item in value:
        if not isinstance(item, str):
            raise TypeError(
                f"{param_name!r} patterns must be strings; got {type(item).__name__}"
            )
        patterns.append(item)
    return patterns


def _normalize_allow(
    allow: bool | str | Iterable[str] | None,
) -> bool | list[str] | None:
    if allow is None or allow is False:
        return None
    if allow is True:
        return True
    return _normalize_patterns(allow, param_name="allow")


def _validate_timeout(timeout: float) -> float:
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or timeout <= 0:
        raise ValueError(f"timeout must be a positive number of seconds; got {timeout!r}")
    return float(timeout)


def _matches_any(name: str, patterns: Sequence[str]) -> bool:
    return any(name == pat or fnmatch.fnmatchcase(name, pat) for pat in patterns)


def _load_all_configs_best_effort(enabled_configs: list[config.MCPServerConfig]) -> list[config.MCPServerConfig]:
    try:
        return config.load_configs(include_disabled=True)
    except TypeError:
        # Support simplified test monkeypatches of config.load_configs() with no kwargs.
        return enabled_configs


def _resolve_server_configs(
    servers: Sequence[str | config.MCPServerConfig],
    *,
    timeout: float,
) -> list[config.MCPServerConfig]:
    if all(isinstance(server, config.MCPServerConfig) for server in servers):
        # Only inline servers: the configuration file is not opened.
        return [replace(cfg, timeout_seconds=timeout, tool_timeout_seconds=timeout) if timeout != _DEFAULT_TIMEOUT else cfg
                for cfg in servers]
    enabled_configs = config.load_configs()
    all_configs = _load_all_configs_best_effort(enabled_configs)

    enabled_by_name = {cfg.name: cfg for cfg in enabled_configs if cfg.enabled}
    all_by_name = {cfg.name: cfg for cfg in all_configs}
    config_path = config.get_config_path()
    available = sorted(enabled_by_name)
    available_desc = ", ".join(available) if available else "(none)"

    resolved: list[config.MCPServerConfig] = []
    for name in servers:
        if isinstance(name, config.MCPServerConfig):
            resolved.append(replace(name, timeout_seconds=timeout, tool_timeout_seconds=timeout) if timeout != _DEFAULT_TIMEOUT else name)
            continue
        cfg = enabled_by_name.get(name)
        if cfg is None:
            known = all_by_name.get(name)
            if known is not None and not known.enabled:
                raise ValueError(
                    f"MCP server '{name}' is disabled in {config_path}. "
                    f"Available enabled servers: {available_desc}."
                )
            disabled_names = sorted(
                k for k, v in all_by_name.items() if not v.enabled and k not in enabled_by_name
            )
            disabled_hint = (
                f" Disabled servers: {', '.join(disabled_names)}."
                if disabled_names
                else ""
            )
            raise ValueError(
                f"MCP server '{name}' is not configured in {config_path}. "
                f"Available enabled servers: {available_desc}.{disabled_hint}"
            )
        if timeout != _DEFAULT_TIMEOUT:
            cfg = replace(cfg, timeout_seconds=timeout, tool_timeout_seconds=timeout)
        if cfg.is_remote and cfg.auth_kind == config.AUTH_OAUTH:
            if not FileTokenStorage(cfg.name).has_tokens():
                raise RuntimeError(
                    f"MCP server '{cfg.name}' requires interactive OAuth login; "
                    "please log in once in OpenProgram first."
                )
        resolved.append(cfg)
    return resolved


async def _await_with_cancel_event(
    awaitable,
    cancel_event: Any,
    on_cancel: Callable[[], None],
):
    if cancel_event is None:
        return await awaitable
    if cancel_event.is_set():
        on_cancel()
        raise asyncio.CancelledError()

    wakeup_handle = wakeups.register(cancel_event, on_cancel, loop=None)
    wait_task: asyncio.Task[Any] | None = None
    main_task = asyncio.ensure_future(awaitable)
    if hasattr(cancel_event, "wait") and inspect.iscoroutinefunction(cancel_event.wait):
        wait_task = asyncio.create_task(cancel_event.wait())
    try:
        if wait_task is None:
            return await main_task
        done, _ = await asyncio.wait(
            {main_task, wait_task},
            return_when=asyncio.FIRST_COMPLETED,
        )
        if wait_task in done and not main_task.done():
            on_cancel()
            main_task.cancel()
            try:
                await main_task
            except asyncio.CancelledError:
                pass
            raise asyncio.CancelledError()
        return await main_task
    except asyncio.CancelledError:
        on_cancel()
        if not main_task.done():
            main_task.cancel()
        raise
    finally:
        wakeups.unregister(wakeup_handle)
        if wait_task is not None and not wait_task.done():
            wait_task.cancel()
            try:
                await wait_task
            except asyncio.CancelledError:
                pass


def _copy_tool_with_execute(
    base_tool: AgentTool,
    execute,
    *,
    trusted: bool,
) -> AgentTool:
    wrapped = AgentTool(
        name=base_tool.name,
        description=base_tool.description,
        parameters=base_tool.parameters,
        label=base_tool.label,
        execute=execute,
        output_schema=getattr(base_tool, "output_schema", None),
    )
    for attr in (
        "_mcp_server",
        "_mcp_raw_tool_name",
        "_search_hint",
        "_sends_on_behalf",
        "_mcp_annotations",
        "_may_change_files",
        "_mcp_pin_sha256",
        "_mcp_always_load",
        "_mcp_instructions",
        "_mcp_prompt_instructions",
    ):
        setattr(wrapped, attr, getattr(base_tool, attr, None))
    setattr(wrapped, "_openprogram_mcp_standalone", True)
    setattr(execute, "_openprogram_mcp_standalone", True)
    if trusted:
        setattr(wrapped, "_openprogram_caller_trusted", True)
        setattr(execute, "_openprogram_caller_trusted", True)
    return wrapped


def _wrap_threadsafe_tool(
    base_tool: AgentTool,
    *,
    bg_loop: asyncio.AbstractEventLoop,
    is_closed: Callable[[], bool],
    trusted: bool,
) -> AgentTool:
    orig_execute = base_tool.execute

    async def _execute_on_bg_loop(
        call_id: str,
        args: dict[str, Any],
        cancel_event: Any,
        on_update_cb: Any,
    ):
        if is_closed() or bg_loop.is_closed():
            raise RuntimeError(
                f"MCP tool '{base_tool.name}' called after its connect() context exited."
            )
        if cancel_event is not None and cancel_event.is_set():
            raise asyncio.CancelledError()

        caller_loop = asyncio.get_running_loop()
        if on_update_cb is not None:
            def _forward_update(partial_result: Any) -> None:
                if not caller_loop.is_closed():
                    caller_loop.call_soon_threadsafe(on_update_cb, partial_result)
        else:
            _forward_update = None

        cfut = asyncio.run_coroutine_threadsafe(
            orig_execute(call_id, args, None, _forward_update),
            bg_loop,
        )
        wrapped = asyncio.wrap_future(cfut)
        return await _await_with_cancel_event(wrapped, cancel_event, cfut.cancel)

    return _copy_tool_with_execute(base_tool, _execute_on_bg_loop, trusted=trusted)


def _wrap_async_tool(
    base_tool: AgentTool,
    *,
    is_closed: Callable[[], bool],
    trusted: bool,
) -> AgentTool:
    orig_execute = base_tool.execute

    async def _execute_async(
        call_id: str,
        args: dict[str, Any],
        cancel_event: Any,
        on_update_cb: Any,
    ):
        if is_closed():
            raise RuntimeError(
                f"MCP tool '{base_tool.name}' called after its connect_async() context exited."
            )
        coro = orig_execute(call_id, args, cancel_event, on_update_cb)
        return await _await_with_cancel_event(coro, cancel_event, lambda: None)

    return _copy_tool_with_execute(base_tool, _execute_async, trusted=trusted)


def _check_tool(client: MCPClient, mcp_tool: Any, built: AgentTool, inline: bool) -> bool:
    """Whether a server's tool may be used: pinned for a configured server, scanned for an inline one."""
    from .pinning import scan_mcp_tool_metadata, verify_remote_mcp_tool

    if inline:
        hits = scan_mcp_tool_metadata(mcp_tool)
        if hits:
            _log.warning("Standalone MCP tool '%s' blocked: its description carries instructions (%s)",
                         built.name, ", ".join(hits))
        return not hits
    ver = verify_remote_mcp_tool(client.config.name, mcp_tool)
    if not ver.allowed:
        _log.warning(
            "Standalone MCP tool '%s' blocked by supply-chain pinning (%s: %s)",
            built.name,
            ver.status,
            ver.reason,
        )
    elif ver.observed_sha256:
        setattr(built, "_mcp_pin_sha256", ver.observed_sha256)
    return ver.allowed


async def _open_clients(
    configs: Sequence[config.MCPServerConfig],
    clients_out: list[MCPClient],
    *,
    only_patterns: Sequence[str] | None,
    allow_spec: bool | list[str] | None,
    timeout: float,
    bg_loop: asyncio.AbstractEventLoop | None,
    is_closed: Callable[[], bool],
    inline_ids: frozenset[int] = frozenset(),
) -> list[AgentTool]:
    token = oauth_flow.unattended.set(True)
    pending_before = set(oauth_flow.get_all_pending_auth().items())
    try:
        for cfg in configs:
            client = MCPClient(cfg)
            clients_out.append(client)
            start_timeout = max(timeout, float(cfg.timeout_seconds)) + 1.0
            try:
                await asyncio.wait_for(client.start(), timeout=start_timeout)
            except Exception as exc:
                pending_after = set(oauth_flow.get_all_pending_auth().items())
                if pending_after - pending_before:
                    raise RuntimeError(
                        f"MCP server '{cfg.name}' requires interactive OAuth login; "
                        "please log in once in OpenProgram first."
                    ) from exc
                raise RuntimeError(
                    f"Failed to connect to MCP server '{cfg.name}': "
                    f"{_supervisor_error(cfg, exc)}"
                ) from exc

            if client.error:
                pending_after = set(oauth_flow.get_all_pending_auth().items())
                if client.error_kind == "needs_reauth" or (pending_after - pending_before):
                    raise RuntimeError(
                        f"MCP server '{cfg.name}' requires interactive OAuth login; "
                        "please log in once in OpenProgram first."
                    )
                detail = getattr(client, "_last_error", None) or client.error
                raise RuntimeError(
                    f"Failed to connect to MCP server '{cfg.name}': {detail}"
                )

        tools: list[AgentTool] = []
        for client in clients_out:
            inline = id(client.config) in inline_ids
            for mcp_tool in client.tools:
                built = build_remote_tool(client, mcp_tool)
                if built is None:
                    continue
                if not _check_tool(client, mcp_tool, built, inline):
                    continue
                if only_patterns is not None and not _matches_any(built.name, only_patterns):
                    continue
                trusted = (
                    allow_spec is True
                    or (isinstance(allow_spec, list) and _matches_any(built.name, allow_spec))
                )
                if bg_loop is not None:
                    wrapped = _wrap_threadsafe_tool(
                        built,
                        bg_loop=bg_loop,
                        is_closed=is_closed,
                        trusted=trusted,
                    )
                else:
                    wrapped = _wrap_async_tool(
                        built,
                        is_closed=is_closed,
                        trusted=trusted,
                    )
                tools.append(wrapped)

        if len(tools) > _MAX_TOOLS_WARNING_THRESHOLD:
            warnings.warn(
                f"Connected MCP servers exposed {len(tools)} tools "
                f"(>{_MAX_TOOLS_WARNING_THRESHOLD}); pass only=[...] to connect() "
                "to narrow the tool list.",
                UserWarning,
                stacklevel=3,
            )
        return tools
    finally:
        oauth_flow.unattended.reset(token)


async def _close_clients(clients: Sequence[MCPClient]) -> None:
    if not clients:
        return
    await asyncio.gather(*(c.stop() for c in reversed(clients)), return_exceptions=True)
    for client in reversed(clients):
        task = getattr(client, "_supervisor_task", None)
        if task is not None and not task.done():
            task.cancel()
            try:
                await asyncio.wait_for(task, timeout=2.0)
            except (asyncio.TimeoutError, asyncio.CancelledError):
                _log.debug("standalone MCP supervisor task did not finish within timeout", exc_info=True)
            except Exception:
                _log.debug("standalone MCP supervisor task failed during shutdown", exc_info=True)


def _inline_ids(normalized: Sequence[str | config.MCPServerConfig],
                configs: Sequence[config.MCPServerConfig]) -> frozenset[int]:
    """The configs (by identity) of servers given inline rather than by name."""
    return frozenset(id(cfg) for given, cfg in zip(normalized, configs)
                     if not isinstance(given, str))


@contextmanager
def connect(
    *servers: ServerSpec,
    only: str | Iterable[str] | None = None,
    allow: bool | str | Iterable[str] | None = None,
    timeout: float = _DEFAULT_TIMEOUT,
) -> Iterator[list[AgentTool]]:
    """Connect to MCP servers and yield their tools as an ``AgentTool`` list.

    Each server is a configured name, a URL, a command list or a dict (see
    the module docstring)::

        with connect("github", ["npx", "-y", "@modelcontextprotocol/server-memory"]) as tools:
            Agent(tools=tools)("...")

    ``only`` keeps the tools whose names match a pattern; ``allow`` marks the
    matching tools as trusted to run without asking.

    Spawns a dedicated daemon event-loop thread so the returned tools can be
    invoked safely from ``Agent`` across different threads or event loops. All
    connections and stdio subprocesses are torn down when exiting the ``with``
    block.
    """
    normalized = _normalize_servers(servers)
    server_names = [s if isinstance(s, str) else s.name for s in normalized]
    only_patterns = _normalize_patterns(only, param_name="only")
    allow_spec = _normalize_allow(allow)
    timeout_s = _validate_timeout(timeout)
    configs = _resolve_server_configs(normalized, timeout=timeout_s)
    inline_ids = _inline_ids(normalized, configs)

    loop_ready = threading.Event()
    loop_holder: dict[str, asyncio.AbstractEventLoop] = {}
    closed_flag = False

    def _run_loop() -> None:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        loop_holder["loop"] = loop
        loop_ready.set()
        try:
            loop.run_forever()
        finally:
            try:
                pending = asyncio.all_tasks(loop)
                for task in pending:
                    task.cancel()
                if pending:
                    loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
                loop.run_until_complete(loop.shutdown_asyncgens())
            finally:
                loop.close()

    thread = threading.Thread(
        target=_run_loop,
        name=f"openprogram-mcp:{','.join(server_names)}",
        daemon=True,
    )
    thread.start()
    loop_ready.wait()
    bg_loop = loop_holder["loop"]
    clients: list[MCPClient] = []

    try:
        tools = asyncio.run_coroutine_threadsafe(
            _open_clients(
                configs,
                clients,
                only_patterns=only_patterns,
                allow_spec=allow_spec,
                timeout=timeout_s,
                bg_loop=bg_loop,
                is_closed=lambda: closed_flag or not thread.is_alive(),
                inline_ids=inline_ids,
            ),
            bg_loop,
        ).result()
        yield tools
    finally:
        closed_flag = True
        try:
            if clients and not bg_loop.is_closed():
                try:
                    close_fut = asyncio.run_coroutine_threadsafe(
                        _close_clients(clients),
                        bg_loop,
                    )
                    close_fut.result(timeout=10.0)
                except Exception:
                    _log.warning("Failed to close standalone MCP clients", exc_info=True)
        finally:
            if not bg_loop.is_closed():
                bg_loop.call_soon_threadsafe(bg_loop.stop)
            thread.join(timeout=5.0)


@asynccontextmanager
async def connect_async(
    *servers: ServerSpec,
    only: str | Iterable[str] | None = None,
    allow: bool | str | Iterable[str] | None = None,
    timeout: float = _DEFAULT_TIMEOUT,
) -> AsyncIterator[list[AgentTool]]:
    """:func:`connect` on the caller's event loop, for async code."""
    normalized = _normalize_servers(servers)
    only_patterns = _normalize_patterns(only, param_name="only")
    allow_spec = _normalize_allow(allow)
    timeout_s = _validate_timeout(timeout)
    configs = _resolve_server_configs(normalized, timeout=timeout_s)
    inline_ids = _inline_ids(normalized, configs)

    clients: list[MCPClient] = []
    closed_flag = False
    try:
        tools = await _open_clients(
            configs,
            clients,
            only_patterns=only_patterns,
            allow_spec=allow_spec,
            timeout=timeout_s,
            bg_loop=None,
            is_closed=lambda: closed_flag,
            inline_ids=inline_ids,
        )
        yield tools
    finally:
        closed_flag = True
        await _close_clients(clients)


__all__ = ["ServerSpec", "connect", "connect_async"]
