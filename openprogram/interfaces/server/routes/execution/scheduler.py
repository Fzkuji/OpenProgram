"""Owner REST API for scheduled tasks."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from openprogram.host._platform.language import chinese_of
from openprogram.interfaces.server.caller import authority_of

from . import event_tasks as event_routes


def _public(task: dict[str, Any]) -> dict[str, Any]:
    """Keep frozen signatures and sandbox details out of the browser model.

    A one-time task that has fired carries ``once_result``; an event task
    carries the state of its checks (``event_state``).
    """
    from openprogram.runtime.scheduler import service

    public = {key: value for key, value in task.items() if key != "execution"}
    if task.get("type") == "event":
        from openprogram.runtime.scheduler import event_tasks

        state = event_tasks.view(task)
        started = next((row for row in state["activity"] if row["what"] == "started"), None)
        return {**public, "event_state": {**state, "activity": None, "last_started": started["at"] if started else None}}
    result = service.once_result(task)
    return public if result is None else {**public, "once_result": result}


def _error(message: str | ValueError, status: int = 400) -> JSONResponse:
    chinese = chinese_of(message)
    return JSONResponse(
        content={"error": {"code": "INVALID_ARGUMENT", "message": str(message),
                           **({"message_zh": chinese} if chinese else {})}},
        status_code=status,
    )


def _may_schedule(request: Request) -> bool:
    """A task runs later as the owner, when no caller is there to check any more."""
    return authority_of(request.scope)["authority_tier"] == "owner"


async def _body(request: Request) -> dict[str, Any] | None:
    try:
        value = await request.json()
    except (UnicodeDecodeError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def register(app) -> None:
    from openprogram.runtime.scheduler import service

    router = APIRouter()
    event_routes.register(router)

    @router.get("/api/scheduler/tasks")
    def list_tasks():
        return JSONResponse(content=[_public(row) for row in service.list_tasks()])

    @router.post("/api/scheduler/tasks")
    async def create_task(request: Request):
        payload = await _body(request)
        if payload is None:
            return _error("request body must be a JSON object")
        if not _may_schedule(request):
            return _error("forbidden", 403)
        try:
            from openprogram.runtime.permissions.authority import local_owner_authority

            task = service.create_task(
                title=payload.get("title"),
                task_type=payload.get("type"),
                prompt=payload.get("prompt"),
                command=payload.get("command"),
                reminder=payload.get("reminder"),
                cron=payload.get("cron"),
                run_at=payload.get("run_at"),
                enabled=payload.get("enabled", True),
                memory_refs=payload.get("memory_refs"),
                notes=payload.get("notes") or "",
                cwd=payload.get("cwd"),
                authority=local_owner_authority(),
                watch=payload.get("watch"),
                event=payload.get("event"),
            )
        except ValueError as exc:
            return _error(exc)
        return JSONResponse(content=_public(task), status_code=201)

    @router.get("/api/scheduler/tasks/{task_id}")
    def get_task(task_id: str):
        task = service.get_task(task_id)
        if task is None:
            return _error("task not found", 404)
        return JSONResponse(content=_public(task))

    @router.patch("/api/scheduler/tasks/{task_id}")
    async def update_task(task_id: str, request: Request):
        payload = await _body(request)
        if payload is None:
            return _error("request body must be a JSON object")
        if not _may_schedule(request):
            return _error("forbidden", 403)
        try:
            from openprogram.runtime.permissions.authority import local_owner_authority

            task = service.update_task(
                task_id, payload, authority=local_owner_authority()
            )
        except KeyError:
            return _error("task not found", 404)
        except ValueError as exc:
            return _error(exc)
        return JSONResponse(content=_public(task))

    @router.delete("/api/scheduler/tasks/{task_id}")
    def delete_task(task_id: str):
        if not service.delete_task(task_id, by="the Scheduler API"):
            return _error("task not found", 404)
        return JSONResponse(content={"ok": True})

    @router.post("/hooks/{task_id}")
    async def call_hook(task_id: str, request: Request):
        """A webhook task's address. The owner login does not guard it
        (``owner_auth``); the task's key does, in ``hooks.receive``."""
        import asyncio
        from openprogram.runtime.scheduler import hooks

        body = bytearray()
        async for chunk in request.stream():
            body.extend(chunk)
            if len(body) > hooks.BODY_MAX:
                return JSONResponse(content={"error": "body_too_large"}, status_code=413)
        headers = {key.lower(): value for key, value in request.headers.items()}
        status, content = await asyncio.to_thread(hooks.receive, task_id, headers, bytes(body))
        return JSONResponse(content=content, status_code=status)

    app.include_router(router)
