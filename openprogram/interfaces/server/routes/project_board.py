"""The board of a project over HTTP: one read, one change by name.

    GET  /api/projects/{id}/board                     the whole board
    GET  /api/projects/{id}/board/agents              whom a task can be given to
    GET  /api/projects/{id}/board/tasks/{task}/history
    POST /api/projects/{id}/board/{action}            ``service.ACTIONS`` with a JSON body

A refusal is ``{"error": sentence, "code": word, "message_zh": sentence}``. Open windows read again
on the ``project_board`` topic. The routes under ``/work-board`` are the same
tasks for workers that hold them under a lease.
"""
from __future__ import annotations

import asyncio
import logging
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from openprogram.host._platform import changes
from openprogram.interfaces.server.routes.projects import _json_body, _require_project_owner

_log = logging.getLogger(__name__)

TOPIC = "project_board"
changes.publish(TOPIC)

_NOT_FOUND = frozenset({"project_missing", "task_missing"})
_BAD_REQUEST = frozenset({"invalid", "title_missing", "parts_missing", "note_missing", "goal_missing", "unknown_action"})


def _refusal(exc: Any) -> JSONResponse:
    status = 404 if exc.code in _NOT_FOUND else 400 if exc.code in _BAD_REQUEST else 409
    return JSONResponse({"error": str(exc), "code": exc.code, **({"message_zh": exc.zh} if exc.zh else {})}, status_code=status)


def register(app) -> None:
    router = APIRouter()

    def answered(work) -> JSONResponse:
        from openprogram.programs.tools.planning.work_board.tasks import BoardError

        try:
            return JSONResponse(work())
        except BoardError as exc:
            return _refusal(exc)
        except ValueError as exc:
            return JSONResponse({"error": str(exc), "code": "invalid"}, status_code=400)

    async def answer(work) -> JSONResponse:
        # The board is read, and its modules are imported, off the event loop.
        return await asyncio.to_thread(answered, work)

    def _service(name: str, *args: Any) -> Any:
        from openprogram.programs.tools.planning.work_board import service

        return getattr(service, name)(*args)

    @router.get("/api/projects/{project_id}/board")
    async def get_board(project_id: str, request: Request):
        _, refused = _require_project_owner(request, scope="projects:read", project_id=project_id)
        return refused or await answer(lambda: _service("view", project_id))

    @router.get("/api/projects/{project_id}/board/agents")
    async def get_board_agents(project_id: str, request: Request):
        _, refused = _require_project_owner(request, scope="projects:read", project_id=project_id)
        return refused or await answer(lambda: {"agents": _service("agents")})

    @router.get("/api/projects/{project_id}/board/tasks/{task_id}/history")
    async def get_board_history(project_id: str, task_id: str, request: Request):
        _, refused = _require_project_owner(request, scope="projects:read", project_id=project_id)
        return refused or await answer(lambda: {"events": _service("history", project_id, task_id)})

    @router.post("/api/projects/{project_id}/board/{action}")
    async def post_board(project_id: str, action: str, request: Request):
        actor, refused = _require_project_owner(request, project_id=project_id)
        if refused is not None:
            return refused
        try:
            body = await _json_body(request)
        except ValueError as exc:
            return JSONResponse({"error": str(exc), "code": "invalid"}, status_code=400)

        def change() -> dict[str, Any]:
            from openprogram.programs.tools.planning.work_board import service
            from openprogram.programs.tools.planning.work_board.tasks import BoardError
            from openprogram.state.authority import is_scoped_principal

            # What the board starts runs as the owner of this computer, so a key
            # that may change the project's records does not start, stop or accept work.
            if is_scoped_principal(actor) and (action in service.WORK or action == "settings"):
                raise BoardError("owner_only", "Only the owner of this computer can start, stop or accept work here.",
                                 "只有这台电脑的所有者可以在这里启动、停止或验收任务。")
            # What it writes is not started by the board itself either: a person has to see it first.
            args = {**body, "hold": True} if is_scoped_principal(actor) else body
            return service.act(project_id, action, args)

        return await answer(change)

    app.include_router(router)
