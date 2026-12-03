"""The gateway's own MCP servers picked for an agent, as one of its config files' writes.

After yetone/magpie ``internal/library/mcp_on.go`` (a Library server given to
the agents ticked for it, taken out of those unticked) (MIT License,
Copyright (c) yetone). ``own_mcp`` says which servers an agent is given and
as what; this makes them part of a :class:`~.base.Write`: the entries to
set, each an object OpenProgram owns whole (``Write.owns``: disconnecting
takes exactly it out, or puts back the user's own of that name), and the
entries written on an earlier connect and no longer picked, deleted now so
an unpicked server leaves the file at once rather than at disconnect.
"""
from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

_log = logging.getLogger(__name__)


def given(at: Any, path: Path, fmt: str) -> tuple[dict[str, Any], tuple[str, ...], list[str]]:
    """``(sets, owns, deletes)`` of the servers ``at.agent`` is given in the
    file at ``path``: ``fmt`` ``"toml"`` for Codex's ``[mcp_servers.<name>]``
    tables, else an ``mcpServers`` object of JSON."""
    from . import own_mcp
    at_key = "mcp_servers" if fmt == "toml" else "mcpServers"
    try:
        if fmt == "toml":
            sets, owns = own_mcp.toml_sets(at.agent.id, at.worker, at.key)
        else:
            sets, owns = own_mcp.json_sets(at.agent.id, at.worker, at.key)
    except Exception:  # noqa: BLE001 - the picks unreadable: none given this time
        _log.debug("own MCP servers not given to %s", at.agent.id, exc_info=True)
        sets, owns = {}, ()
    prefix = f"{at_key}.{own_mcp.PREFIX}"
    previous = ((at.previous or {}).get("files") or {}).get(str(path)) or {}
    wrote = previous.get("wrote") or {}
    stale = [key for key, value in wrote.items()
             if key.startswith(prefix) and key not in sets and isinstance(value, dict) and "set" in value]
    return dict(sets), tuple(owns), stale


__all__ = ["given"]
