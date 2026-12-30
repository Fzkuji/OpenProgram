"""Settings > Import: the setup of other agents on this computer.

Endpoints, all for the owner alone:
  GET  /api/app-import          what the other apps have, each item with
                                whether it is here already
  POST /api/app-import          {items: [id], with_secrets: [id],
                                conversations: [session id]} → what became of each
  POST /api/app-import/preview  {id} → the item with the text it would bring
  GET  /api/app-import/history  the last imports
  POST /api/app-import/undo     {run: id} → what became of each; the last
                                import without an id

The names of secrets are in the answer, their values never. The work is in
:mod:`openprogram.operations.app_import`.
"""
from __future__ import annotations

import asyncio
import importlib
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
    """Load the servers whose configuration an import or its undo changed, one
    after another, and stop those that are gone; the MCP page shows each one's state."""
    from openprogram.extensions.mcp.config import load_configs
    from openprogram.interfaces.server.routes.catalog.mcp import _clear_tokens, _forget_tools, _loaded_registry

    registry = await _loaded_registry()
    # blocking-ok: the registry has loaded it
    from openprogram.extensions.mcp.oauth_flow import unattended
    configs = {c.name: c for c in await asyncio.to_thread(load_configs, include_disabled=True)}
    unattended.set(True)  # This task's alone. A sign-in starts with a button.
    for name in names:
        try:
            if name in configs:
                await registry.add_server(configs[name])
            else:
                await registry.remove_server(name)
                await asyncio.to_thread(_clear_tokens, name)
                await asyncio.to_thread(_forget_tools, name)
        except Exception:  # noqa: BLE001 - its status says why; the next one starts all the same
            _log.warning("the imported MCP server %s did not start", name, exc_info=True)


def _start(names: list[str]) -> None:
    if names:
        task = asyncio.create_task(_start_servers(names), name="app-import-mcp-start")
        _starting.add(task)
        task.add_done_callback(_starting.discard)


def _scan() -> dict[str, Any]:
    from openprogram.operations import app_import
    return app_import.scan()


def _preview(ident: str) -> dict[str, Any]:
    from openprogram.operations import app_import
    return app_import.preview(ident)


def _history() -> dict[str, Any]:
    from openprogram.operations import app_import
    return {"runs": app_import.history()}


def _bring(items: list[str], with_secrets: list[str], conversations: list[str]) -> dict[str, Any]:
    from openprogram.operations import app_import
    outcome = app_import.bring(items, with_secrets, conversations)
    _announce([r for r in outcome["results"] if r["status"] in ("added", "updated")])
    return outcome


def _undo(run: str) -> dict[str, Any]:
    from openprogram.operations import app_import
    outcome = app_import.undo(run)
    _announce([r for r in outcome["results"] if r["status"] == "undone"])
    return outcome


def _load(outcome: dict[str, Any]) -> None:
    """What ``/import`` changed, from the thread the command runs in."""
    from openprogram.interfaces.server import server

    _announce([r for r in outcome["results"] if r["status"] in ("added", "updated", "undone")])
    loop = server._loop
    if loop is not None and loop.is_running():
        for work in (_start_servers(outcome["servers"]), _delete_conversations(outcome.get("conversations") or [])):
            asyncio.run_coroutine_threadsafe(work, loop)


def _announce(changed: list[dict[str, Any]]) -> None:
    """Load what changed into this worker and tell the open pages."""
    from openprogram.interfaces.server.routes.catalog.skills import _emit
    from openprogram.interfaces.server.websocket_actions.project import _projects_changed
    from openprogram.interfaces.server.websocket_actions.session.permission_rules import _broadcast_permission_rules

    kinds = {row["kind"] for row in changed}
    if "plugin" in kinds:
        from openprogram.extensions.plugins import loader
        try:
            loader.rescan()
            loader.load_enabled()
        except Exception:  # noqa: BLE001 - the plugins are installed; their page says what is wrong
            _log.warning("the imported plugins were not loaded", exc_info=True)
        _emit("plugins:changed", {})
    for row in changed:
        if row["kind"] in ("skill", "plugin"):
            _emit("skills:changed", {"name": row["target"]})
    if "rule_file" in kinds or "mcp" in kinds or any(row.get("folder") for row in changed):
        _tell(_projects_changed)  # A project's servers, rules and settings register its folder.
    if "setting" in kinds:
        _tell(lambda: _broadcast_permission_rules("", is_global=True))
        from openprogram.operations.app_import.writers import project_at
        for folder in dict.fromkeys(row["folder"] for row in changed if row.get("kind") == "setting" and row.get("folder")):
            project = project_at(folder)
            if project is not None:
                _tell(lambda pid=project.id: _broadcast_permission_rules(pid))


def _tell(send: Any) -> None:
    try:
        send()
    except Exception:  # noqa: BLE001 - what was imported is saved; an open page reads it on its next visit
        _log.warning("an import was not announced to the open pages", exc_info=True)


async def _delete_conversations(ids: list[str]) -> int:
    """Delete the conversations an undone import had brought; how many are gone."""
    sessions = await asyncio.to_thread(importlib.import_module, "openprogram.interfaces.server.websocket_actions.session")
    errors = await sessions.delete_sessions(ids)
    return sum(error is None for error in errors.values())


def register(app):
    from openprogram.operations import import_loading

    import_loading.loads_with(_load)

    def answer(content: Any, status: int = 200) -> JSONResponse:
        return JSONResponse(content, status_code=status, headers={"Cache-Control": "no-store"})

    async def read(what: Any) -> JSONResponse:
        """Its answer, or why there is none, which the page shows beside Try again."""
        try:
            return answer(await asyncio.to_thread(what))
        except Exception as exc:  # noqa: BLE001 - said to the person
            _log.warning("the setup of other apps was not read", exc_info=True)
            return answer({"error": f"{type(exc).__name__}: {exc}"}, 500)

    @app.get("/api/app-import")
    async def api_app_import_scan(request: Request):
        _, refused = require_owner_route(request, "system:read")
        if refused is not None:
            return refused
        return await read(_scan)

    @app.post("/api/app-import")
    async def api_app_import(request: Request, body: Any = Body(default=None)):
        _, refused = require_owner_route(request, "system:reload")
        if refused is not None:
            return refused
        body = body if isinstance(body, dict) else {}
        items, with_secrets, conversations = (
            _ids(body.get(key, [])) for key in ("items", "with_secrets", "conversations"))
        if items is None or with_secrets is None or conversations is None or not (items or conversations):
            return answer({"error": "items must be a list of ids, with_secrets one of some of them"}, 400)
        outcome = await asyncio.to_thread(_bring, items, with_secrets, conversations)
        _start(outcome["servers"])
        return answer(outcome)

    @app.post("/api/app-import/preview")
    async def api_app_import_preview(request: Request, body: Any = Body(default=None)):
        _, refused = require_owner_route(request, "system:read")
        if refused is not None:
            return refused
        ident = body.get("id") if isinstance(body, dict) else None
        if not isinstance(ident, str):
            return answer({"error": "id must name an item"}, 400)
        try:
            return answer(await asyncio.to_thread(_preview, ident))
        except LookupError:
            return answer({"error": "no longer there"}, 404)

    @app.get("/api/app-import/history")
    async def api_app_import_history(request: Request):
        _, refused = require_owner_route(request, "system:read")
        if refused is not None:
            return refused
        return await read(_history)

    @app.post("/api/app-import/undo")
    async def api_app_import_undo(request: Request, body: Any = Body(default=None)):
        _, refused = require_owner_route(request, "system:reload")
        if refused is not None:
            return refused
        run = body.get("run", "") if isinstance(body, dict) else ""
        if not isinstance(run, str):
            return answer({"error": "run must be the id of an import"}, 400)
        try:
            outcome = await asyncio.to_thread(_undo, run)
        except LookupError as exc:
            return answer({"error": str(exc)}, 404)
        _start(outcome["servers"])
        sessions = outcome.pop("conversations")
        outcome["conversations_deleted"] = await _delete_conversations(sessions)
        outcome["conversations_kept"] += len(sessions) - outcome["conversations_deleted"]
        return answer(outcome)
