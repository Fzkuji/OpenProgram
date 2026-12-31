"""Owner REST API for tasks that start when something happens (``runtime.scheduler.event_tasks``).

What such a task can look at, a test of an event before the task is made,
a task's checks and what came of them, and the accounts the checks read.
``/run`` starts a task of any type at once.
Accounts are the owner's to add; their secrets go in and never come out.
"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse

from openprogram.host._platform.language import chinese_of


def _refused(en: str, zh: str = "", status: int = 400) -> JSONResponse:
    return JSONResponse({"error": {"code": "INVALID_ARGUMENT", "message": en, "message_zh": zh or en}}, status_code=status)


def _not_the_owner(request: Request) -> JSONResponse | None:
    from openprogram.interfaces.server.rbac import require_owner_route

    return require_owner_route(request)[1]


async def _answer(call: Any, *arguments: Any, status: int = 200) -> JSONResponse:
    """Run a call that may take as long as a server does, and answer with what it gives."""
    return await run_in_threadpool(_result, call, arguments, status)


def _result(call: Any, arguments: tuple[Any, ...], status: int) -> JSONResponse:
    from openprogram.runtime.scheduler.event_sources import SourceError

    try:
        return JSONResponse(call(*arguments), status_code=status)
    except KeyError:
        return _refused("not found", "未找到", 404)
    except SourceError as exc:
        return _refused(exc.en, exc.zh)
    except ValueError as exc:
        return _refused(str(exc), chinese_of(exc))


async def _fields(request: Request) -> dict[str, Any] | None:
    try:
        value = await request.json()
    except (UnicodeDecodeError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def _task(task_id: str, *, any_type: bool = False) -> dict[str, Any]:
    from openprogram.runtime.scheduler import service

    task = service.get_task(task_id)
    if task is None or not any_type and task.get("type") != "event":
        raise KeyError(task_id)
    return task


def _channels() -> list[dict[str, Any]]:
    from openprogram.interfaces.channels import accounts

    return [{"channel": row.channel, "account": row.account_id} for row in accounts.list_all_accounts()
            if accounts.is_enabled(row.channel, row.account_id) and accounts.is_configured(row.channel, row.account_id)]


def _sources() -> dict[str, Any]:
    from openprogram.runtime.scheduler import event_sources
    from openprogram.runtime.scheduler.event_sources import service as services
    from openprogram.state import event_accounts

    return {
        "accounts": event_accounts.accounts(),
        "mail_providers": {domain: event_accounts.mail_provider(f"x@{domain}") for domain in event_accounts.MAIL_PROVIDERS},
        "services": {kind: services.services(kind) for kind in ("mail", "calendar", "service")},
        "channels": _channels(),
        "default_cron": event_sources.DEFAULT_CRON,
        "most_runs": event_sources.DEFAULT_MOST_RUNS,
        "repository_events": list(event_sources.REPOSITORY_EVENTS),
    }


def _state(task_id: str) -> dict[str, Any]:
    from openprogram.runtime.scheduler import event_tasks

    return event_tasks.view(_task(task_id))


def _check(task_id: str) -> dict[str, Any]:
    from openprogram.runtime.scheduler import event_tasks

    return event_tasks.look(_task(task_id), by_hand=True)


def _run(task_id: str) -> dict[str, Any]:
    from openprogram.runtime.scheduler import worker

    return worker.run_now(_task(task_id, any_type=True))


def _try(event: dict[str, Any]) -> dict[str, Any]:
    from openprogram.runtime.scheduler import event_tasks

    return event_tasks.attempt(event)


def _add(fields: dict[str, Any]) -> dict[str, Any]:
    from openprogram.runtime.scheduler.event_sources import account_check

    return account_check.add(fields)


def _change(account_id: str, fields: dict[str, Any]) -> dict[str, Any]:
    from openprogram.runtime.scheduler.event_sources import account_check

    return account_check.update(account_id, fields)


def _folders(account_id: str) -> list[str]:
    from openprogram.runtime.scheduler.event_sources import account_check

    return account_check.folders_of(account_id)


def _remove(account_id: str) -> dict[str, Any]:
    from openprogram.state import event_accounts

    if not event_accounts.remove(account_id):
        raise KeyError(account_id)
    return {"ok": True}


def register(router: APIRouter) -> None:
    @router.get("/api/scheduler/event-sources")
    async def sources(request: Request):
        return _not_the_owner(request) or await _answer(_sources)

    @router.post("/api/scheduler/event-sources/try")
    async def attempt(request: Request):
        refused = _not_the_owner(request)
        if refused is not None:
            return refused
        event = await _fields(request)
        if event is None:
            return _refused("request body must be a JSON object")
        return await _answer(_try, event)

    @router.get("/api/scheduler/tasks/{task_id}/events")
    async def state(task_id: str, request: Request):
        return _not_the_owner(request) or await _answer(_state, task_id)

    @router.post("/api/scheduler/tasks/{task_id}/check")
    async def check(task_id: str, request: Request):
        return _not_the_owner(request) or await _answer(_check, task_id)

    @router.post("/api/scheduler/tasks/{task_id}/run")
    async def run(task_id: str, request: Request):
        return _not_the_owner(request) or await _answer(_run, task_id)

    @router.post("/api/scheduler/event-accounts")
    async def add_account(request: Request):
        refused = _not_the_owner(request)
        if refused is not None:
            return refused
        fields = await _fields(request)
        if fields is None:
            return _refused("request body must be a JSON object")
        return await _answer(_add, fields, status=201)

    @router.patch("/api/scheduler/event-accounts/{account_id}")
    async def change_account(account_id: str, request: Request):
        refused = _not_the_owner(request)
        if refused is not None:
            return refused
        fields = await _fields(request)
        if fields is None:
            return _refused("request body must be a JSON object")
        return await _answer(_change, account_id, fields)

    @router.delete("/api/scheduler/event-accounts/{account_id}")
    async def remove_account(account_id: str, request: Request):
        return _not_the_owner(request) or await _answer(_remove, account_id)

    @router.get("/api/scheduler/event-accounts/{account_id}/folders")
    async def folders(account_id: str, request: Request):
        return _not_the_owner(request) or await _answer(_folders, account_id)


__all__ = ["register"]
