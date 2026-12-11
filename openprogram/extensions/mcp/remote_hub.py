"""Another computer's OpenProgram's MCP hub, as a server of OpenProgram's MCP page.

After yetone/magpie ``internal/library/bridge_mcp.go`` (``adoptBridge``,
``adoptBridges``, ``SetRemoteMCP``, ``routerAt``) (MIT License, Copyright
(c) yetone). A remote OpenProgram provider whose ``mcp`` switch is on, and
whose list says its hub has servers to give, is given one server here
(``models/gateway/remote_openprogram.py`` ``wanted_hubs``): named for the
provider, over streamable HTTP at that computer's hub
(``/gateway/mcp/openprogram/hub``), with the provider's key and this hub's
name in ``X-OpenProgram-Router``. It is then a server as any other: its
tools are OpenProgram's own and this hub's, as ``<provider>__<tool>``.

* What isn't wanted any more (the switch off, the provider gone, found to be
  this computer) is taken out; the provider's address or key changed, the
  server's change too.
* A server of the user's own name is never written over: the remote's is
  named ``<provider>-remote`` then. A server the user has at that
  computer's hub already is the one: none is added beside it.
* A server of this kind is told apart by its router header at an
  OpenProgram hub's address; the other computer's hub gives a request that
  carries it none of its own remotes' hubs back (``mcp_hub.servers``), so
  two OpenPrograms that are each the other's provider don't ask round.

The MCP page's file is written here; the running client is brought in line
on the Worker's loop (``registry.add_server``, ``restart_server``,
``remove_server``).
"""
from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from typing import Any, Optional
from urllib.parse import urlparse

from .config import HTTP, MCPServerConfig, load_configs_with_revision, save_configs_revision

_log = logging.getLogger(__name__)

#: The header that marks a request of another OpenProgram's router
#: (``models/gateway/mcp/hub.py`` ``ROUTER_HEADER``).
ROUTER_HEADER = "X-OpenProgram-Router"
#: Where an OpenProgram serves its hub (``mcp_hub.path()``).
HUB_PATH = "/gateway/mcp/openprogram/hub"
#: How long a call of a remote's hub may take: its own servers' waits are
#: held there.
CALL_WAIT = 60.0


def _header(headers: dict[str, str], name: str) -> str:
    want = name.lower()
    return next((v for k, v in (headers or {}).items() if k.lower() == want), "")


def is_bridge(cfg: MCPServerConfig) -> bool:
    """A server made here for a remote's hub: at an OpenProgram hub, asked as a router."""
    return (cfg.type == HTTP and bool(_header(cfg.headers, ROUTER_HEADER))
            and urlparse(cfg.url or "").path.rstrip("/") == HUB_PATH)


def _at_hub(url: str, hub: str) -> bool:
    """``url`` is the hub at ``hub``'s address (magpie ``routerAt``)."""
    a, b = urlparse(url or ""), urlparse(hub)
    return (a.scheme.lower(), a.netloc.lower()) == (b.scheme.lower(), b.netloc.lower()) \
        and a.path.rstrip("/").startswith(HUB_PATH)


def _owner(cfg: MCPServerConfig, wanted: dict[str, dict[str, Any]]) -> str:
    """The provider a bridge is of, by its name."""
    for pid in wanted:
        if cfg.name in (pid, f"{pid}-remote"):
            return pid
    if cfg.name.endswith("-remote"):
        return cfg.name[: -len("-remote")]
    return cfg.name


def plan(wanted: dict[str, dict[str, Any]]) -> dict[str, list[MCPServerConfig] | list[str]]:
    """Bring the MCP page's file in line with ``wanted`` (``{provider id:
    {"name", "url", "headers"}}``) and say what changed: ``{"added",
    "changed", "removed"}`` (magpie ``adoptBridges``)."""
    configs, revision = load_configs_with_revision(include_disabled=True)
    added: list[MCPServerConfig] = []
    changed: list[MCPServerConfig] = []
    removed: list[str] = []
    kept: list[MCPServerConfig] = []
    have: dict[str, MCPServerConfig] = {}
    for cfg in configs:
        if not is_bridge(cfg):
            kept.append(cfg)
            continue
        pid = _owner(cfg, wanted)
        want = wanted.get(pid)
        if want is None or pid in have:
            removed.append(cfg.name)
            continue
        have[pid] = cfg
        if cfg.url != want["url"] or dict(cfg.headers) != dict(want["headers"]):
            cfg.url, cfg.headers = want["url"], dict(want["headers"])
            changed.append(cfg)
        kept.append(cfg)
    names = {cfg.name for cfg in kept}
    for pid, want in wanted.items():
        if pid in have:
            continue
        if any(not is_bridge(cfg) and cfg.is_remote and _at_hub(cfg.url, want["url"]) for cfg in kept):
            continue  # the user's own server at that hub is the one
        name = str(want.get("name") or pid)
        if name in names:
            name = f"{name}-remote"
            if name in names:
                continue
        cfg = MCPServerConfig(name=name, type=HTTP, url=want["url"], headers=dict(want["headers"]),
                              timeout_seconds=CALL_WAIT)
        kept.append(cfg)
        names.add(name)
        added.append(cfg)
    if added or changed or removed:
        save_configs_revision(kept, expected_revision=revision)
    return {"added": added, "changed": changed, "removed": removed}


async def apply(changes: dict[str, Any]) -> None:
    """Bring the running MCP client in line with what :func:`plan` changed."""
    from . import registry
    for name in changes.get("removed") or []:
        await registry.remove_server(name)
    for cfg in changes.get("changed") or []:
        await registry.restart_server(cfg.name, cfg)
    for cfg in changes.get("added") or []:
        await registry.add_server(cfg)


def sync(wanted: dict[str, dict[str, Any]], loop: Optional[asyncio.AbstractEventLoop]) -> dict[str, Any]:
    """Write ``wanted`` to the MCP page and, on ``loop`` (the Worker's), bring
    its client in line; the file alone without a loop (the next start)."""
    changes = plan(wanted)
    if any(changes.values()) and loop is not None and loop.is_running():
        future = asyncio.run_coroutine_threadsafe(apply(changes), loop)
        future.add_done_callback(_said)
    return changes


def _said(future: Any) -> None:
    exc = future.exception()
    if exc is not None:
        _log.warning("a remote OpenProgram's MCP hub wasn't connected: %s", exc)


def install(loop_of: Callable[[], Optional[asyncio.AbstractEventLoop]]) -> None:
    """Hand the models layer the way to give the remotes' hubs a server
    (``remote_openprogram.sync_hub``), run on the loop ``loop_of`` gives."""
    from openprogram.models.gateway import remote_openprogram
    remote_openprogram.sync_hub = lambda wanted: sync(wanted, loop_of())


__all__ = ["HUB_PATH", "ROUTER_HEADER", "apply", "install", "is_bridge", "plan", "sync"]
