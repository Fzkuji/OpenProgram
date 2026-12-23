"""Settings > Import: the setup of other agents on this computer.

Endpoints, both for the owner alone:
  GET  /api/app-import   what Claude Code, Codex, Cursor, Antigravity and Hermes
                         have, each item with whether it is here already
  POST /api/app-import   {items: [id], with_secrets: [id]} → what became of each

The names of secrets are in the answer, their values never. The work is in
:mod:`openprogram.operations.app_import`.
"""
from __future__ import annotations

import asyncio
import logging
from typing import Any

from fastapi import Body, Request
from fastapi.responses import JSONResponse

from openprogram.interfaces.server.rbac import require_owner_route

_log = logging.getLogger(__name__)
#: Keeps the starts of new MCP servers until they end; a loop holds its tasks weakly.
_starting: set[asyncio.Task] = set()


def _ids(value: Any) -> list[str] | None:
    return value if isinstance(value, list) and all(isinstance(i, str) for i in value) else None


async def _start_servers(names: list[str]) -> None:
    """Load the new servers one after another; the MCP page shows each one's state."""
    from openprogram.extensions.mcp.config import load_configs
    from openprogram.extensions.mcp.oauth_flow import unattended
    from openprogram.interfaces.server.routes.catalog.mcp import _loaded_registry

    registry = await _loaded_registry()
    configs = await asyncio.to_thread(load_configs, include_disabled=True)
    unattended.set(True)  # This task's alone. A sign-in starts with a button of the MCP page.
    for config in configs:
        if config.name in names:
            try:
                await registry.add_server(config)
            except Exception:  # noqa: BLE001 - its status says why; the next one starts all the same
                _log.warning("the imported MCP server %s did not start", config.name, exc_info=True)


def _scan() -> dict[str, Any]:
    from openprogram.operations import app_import
    return app_import.scan()


def _bring(items: list[str], with_secrets: list[str]) -> dict[str, Any]:
    from openprogram.operations import app_import
    outcome = app_import.bring(items, with_secrets)
    _announce(outcome["results"])
    return outcome


def _announce(results: list[dict[str, Any]]) -> None:
    from openprogram.interfaces.server.routes.catalog.skills import _emit
    from openprogram.interfaces.server.websocket_actions.session.permission_rules import _broadcast_permission_rules

    added = [r for r in results if r["status"] == "added"]
    for result in added:
        if result["kind"] == "skill":
            _emit("skills:changed", {"name": result["target"]})
    if any(r["kind"] == "setting" for r in added):
        try:
            _broadcast_permission_rules("", is_global=True)
        except Exception:  # noqa: BLE001 - the rules are saved; an open page reads them on its next visit
            _log.warning("the imported permission rules were not announced", exc_info=True)


def register(app):
    @app.get("/api/app-import")
    async def api_app_import_scan(request: Request):
        _, refused = require_owner_route(request, "system:read")
        if refused is not None:
            return refused
        return JSONResponse(await asyncio.to_thread(_scan), headers={"Cache-Control": "no-store"})

    @app.post("/api/app-import")
    async def api_app_import(request: Request, body: Any = Body(default=None)):
        _, refused = require_owner_route(request, "system:reload")
        if refused is not None:
            return refused
        items = _ids(body.get("items")) if isinstance(body, dict) else None
        with_secrets = _ids(body.get("with_secrets", [])) if isinstance(body, dict) else None
        if not items or with_secrets is None:
            return JSONResponse({"error": "items must be a list of ids, with_secrets one of some of them"},
                                status_code=400)
        outcome = await asyncio.to_thread(_bring, items, with_secrets)
        if outcome["servers"]:
            task = asyncio.create_task(_start_servers(outcome["servers"]), name="app-import-mcp-start")
            _starting.add(task)
            task.add_done_callback(_starting.discard)
        return JSONResponse(outcome, headers={"Cache-Control": "no-store"})
