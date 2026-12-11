"""The MCP servers the gateway serves itself, as an app that gives a model MCP servers asks for them.

After yetone/magpie ``internal/gateway/own_mcp.go`` (``OwnMCPPath``,
``ownMCP``, ``ownMCPList``, ``SignedInMCP``, ``signedInMCP``,
``OwnMCPTools``) (MIT License, Copyright (c) yetone).

``GET /gateway/openai/v1/openprogram/mcp`` answers ``{servers, signedIn}``:
``servers`` are OpenProgram's own MCP servers this process serves
(``mcp_serve.find``), each ``{name, title, path, tools}`` with its path on
the gateway (streamable HTTP, called with the gateway key) and its tools'
names where its module names them; ``signedIn`` are the remote servers
OpenProgram is signed in to and lends (``mcp_forward.lends``), each
``{name, url, path}``, which an app matches to its own entry by name and
URL and calls at ``path``, where the gateway carries OpenProgram's sign-in
(the token stays in OpenProgram). ``signedIn`` is told to a caller on this
computer alone. Nothing in either is a credential.
"""
from __future__ import annotations

import importlib
import logging
from typing import Any
from urllib.parse import quote, urlparse

from .mcp import serve as mcp_serve

_log = logging.getLogger(__name__)

PATH = "/gateway/openai/v1/openprogram/mcp"
def _offers() -> list[tuple[str, str]]:
    from .agents import own_mcp
    return [(o.name, o.title) for o in own_mcp.OFFERS]


def _tools(name: str) -> list[str]:
    try:
        module = importlib.import_module(f"{__package__}.mcp.{name.replace('-', '_')}")
    except ImportError:
        return []
    tools = getattr(module, "TOOLS", None)
    return [str(t) for t in tools] if isinstance(tools, (list, tuple)) else []


def own() -> list[dict[str, Any]]:
    """OpenProgram's own MCP servers this process serves (magpie ``ownMCP``)."""
    out = []
    for name, title in _offers():
        try:
            served = mcp_serve.find(name) is not None
        except Exception:  # noqa: BLE001 - a server that fails to load isn't listed
            _log.debug("MCP server %s not loaded", name, exc_info=True)
            served = False
        if served:
            out.append({"name": "openprogram-" + name, "title": title, "path": mcp_serve.PATH + name,
                        "tools": _tools(name)})
    return out


def signed_in() -> list[dict[str, Any]]:
    """The remote servers OpenProgram is signed in to and lends (magpie ``signedInMCP``)."""
    from .mcp import forward as mcp_forward, port as mcp_port
    out = []
    for cfg in mcp_port.servers():
        url = str(getattr(cfg, "url", "") or "")
        if urlparse(url).scheme not in ("http", "https"):
            continue
        try:
            lent = mcp_forward.lends(cfg)
        except Exception:  # noqa: BLE001 - a sign-in that can't be read isn't lent
            lent = False
        if lent:
            out.append({"name": cfg.name, "url": url, "path": mcp_forward.PATH + quote(cfg.name, safe="")})
    return out


def listing(local: bool) -> dict[str, Any]:
    """What ``GET`` :data:`PATH` answers (magpie ``ownMCPList``)."""
    out: dict[str, Any] = {"servers": own()}
    if local:
        out["signedIn"] = signed_in()
    return out


__all__ = ["PATH", "listing", "own", "signed_in"]
