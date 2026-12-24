"""Routine routes — the saved routines of this computer, for the Skills page.

Endpoints (``{slug}`` is the routine's folder name, ``weekly-report``):
  GET    /api/routines                    every routine: what it does, its inputs, its schedule
  GET    /api/routines/{slug}             one with its steps, checks, corrections and whole text
  PUT    /api/routines/{slug}             {routine | text, sha256} → the changed routine
  DELETE /api/routines/{slug}             the routine and its schedule
  POST   /api/routines/{slug}/run         {inputs} → {message}: what a new conversation is asked
  POST   /api/routines/{slug}/restore     brings the text before the last change back
  PUT    /api/routines/{slug}/schedule    {cron, inputs, enabled} → the routine
  DELETE /api/routines/{slug}/schedule    ends the schedule
  GET    /api/routines/{slug}/file        the file to share, without the schedule
  POST   /api/routines/import             {text, file, title?, save?, replace?} → what the file holds, or the
                                          saved routine

A routine is instructions every conversation of this instance can open, and
its schedule runs with the owner's rights, so the scoped identities (an API
key among them) get 403 for all of it. What was refused answers with
``error``, ``error_zh`` and a ``code`` the page tells apart (``extensions/skills/routines.py``).
"""
from __future__ import annotations

import asyncio
from typing import Any, Callable
from urllib.parse import quote

from fastapi import Request
from fastapi.responses import JSONResponse, Response

from .project_scope import refuse_limited
from .skills import _emit, _json_object

_STATUS = {"not_found": 404, "changed": 409, "exists": 409, "unchanged": 409}


def _answer(work: Callable[[], Any]) -> JSONResponse:
    """What ``work`` returns as JSON, or the reason it was refused."""
    from openprogram.extensions.skills.routines import RoutineError

    try:
        return JSONResponse(work(), headers={"Cache-Control": "no-store"})
    except RoutineError as exc:
        return JSONResponse({"error": str(exc), "error_zh": exc.zh, "code": exc.code}, status_code=_STATUS.get(exc.code, 400))
    except OSError as exc:
        return JSONResponse({"error": f"The routine's file cannot be used: {exc}",
                             "error_zh": f"无法使用这个 routine 的文件：{exc}", "code": "file"}, status_code=500)


def _saved(saved: Any) -> dict[str, Any]:
    """A routine that was just changed: every window reads its lists again."""
    from openprogram.extensions.skills import routines

    _emit("skills:changed", {"name": saved.name})
    return routines.as_dict(saved, whole=True)


def _listing() -> dict[str, Any]:
    from openprogram.extensions.skills import routines

    found = routines.saved_routines()
    tasks = routines.planned_tasks(found)
    return {"routines": [routines.as_dict(item, tasks=tasks) for item in found]}


def _change(slug: str, body: dict[str, Any]) -> dict[str, Any]:
    from openprogram.extensions.skills import routines

    sha256 = str(body.get("sha256") or "") or None
    if isinstance(body.get("text"), str):
        return _saved(routines.save_text(slug, body["text"], sha256=sha256))
    parts = body.get("routine")
    if not isinstance(parts, dict):
        raise routines.RoutineError("Send the routine's parts or its text.")
    before = routines.found(slug)
    if before.routine.unread:
        raise routines.RoutineError("The file has lines this form cannot keep. Change its text instead.", "unread",
                                    zh="文件里有表单无法保留的内容，请改为以文本修改。")

    def listed(key: str, kept: list) -> list:
        value = parts.get(key, kept)
        return value if isinstance(value, list) else [value]

    old = before.routine
    routine = routines.Routine(
        title=str(parts.get("title", old.title)), description=str(parts.get("description", old.description)),
        inputs=listed("inputs", old.inputs), steps=listed("steps", old.steps), checks=listed("checks", old.checks),
        corrections=listed("corrections", old.corrections), other=old.other)
    return _saved(routines.save(routine, leaf=before.leaf, sha256=sha256))


def _remove(slug: str) -> dict[str, Any]:
    from openprogram.extensions.skills import routines

    gone = routines.remove(slug)
    _emit("skills:changed", {"name": gone.name})
    return {"ok": True}


def _restore(slug: str) -> dict[str, Any]:
    from openprogram.extensions.skills import routines

    return _saved(routines.restore(slug))


def _run(slug: str, body: dict[str, Any]) -> dict[str, Any]:
    from openprogram.extensions.skills import routines

    return {"message": routines.run_request(routines.found(slug), _inputs(body))}


def _inputs(body: dict[str, Any]) -> dict[str, Any]:
    return body["inputs"] if isinstance(body.get("inputs"), dict) else {}


def _plan(slug: str, body: dict[str, Any]) -> dict[str, Any]:
    from openprogram.extensions.skills import routines

    saved, _task = routines.schedule(routines.found(slug), str(body.get("cron") or ""), _inputs(body),
                                     enabled=body.get("enabled") is not False)
    return _saved(saved)


def _end_plan(slug: str) -> dict[str, Any]:
    from openprogram.extensions.skills import routines

    routines.unschedule(routines.found(slug), by="the Skills page")
    return _saved(routines.found(slug))


def _import(body: dict[str, Any]) -> dict[str, Any]:
    from openprogram.extensions.skills import routines

    text, file, title = (str(body.get(key) or "") for key in ("text", "file", "title"))
    if body.get("save") is True:
        return _saved(routines.import_file(text, file=file, title=title, replace_saved=body.get("replace") is True))
    text, hidden = routines.without_hidden(text)
    routine, _front = routines.read_file(text, file=file)
    return {
        "title": routine.title, "description": routine.description,
        "inputs": [item.to_dict() for item in routine.inputs], "steps": routine.steps, "checks": routine.checks,
        "corrections": routine.corrections, "other": routine.other, "text": text,
        # Lines no part of a routine holds: they are not saved.
        "unread": routine.unread,
        # Characters nobody would have seen in the text; they are taken out of it.
        "hidden": hidden,
        "saved_already": routines.load(routine.slug) is not None,
    }


def register(app) -> None:
    async def write(request: Request, work: Callable[..., Any], *args: Any) -> JSONResponse:
        if (refused := refuse_limited(request)) is not None:
            return refused
        body = await _json_object(request)
        return await asyncio.to_thread(_answer, lambda: work(*args, body))

    @app.get("/api/routines")
    def list_routines(request: Request):
        return refuse_limited(request) or _answer(_listing)

    @app.post("/api/routines/import")
    async def import_routine(request: Request):
        return await write(request, _import)

    @app.get("/api/routines/{slug}")
    def get_routine(slug: str, request: Request):
        from openprogram.extensions.skills import routines

        return refuse_limited(request) or _answer(lambda: routines.as_dict(routines.found(slug), whole=True))

    @app.put("/api/routines/{slug}")
    async def change_routine(slug: str, request: Request):
        return await write(request, _change, slug)

    @app.delete("/api/routines/{slug}")
    def delete_routine(slug: str, request: Request):
        return refuse_limited(request) or _answer(lambda: _remove(slug))

    @app.post("/api/routines/{slug}/run")
    async def run_routine(slug: str, request: Request):
        return await write(request, _run, slug)

    @app.post("/api/routines/{slug}/restore")
    def restore_routine(slug: str, request: Request):
        return refuse_limited(request) or _answer(lambda: _restore(slug))

    @app.put("/api/routines/{slug}/schedule")
    async def schedule_routine(slug: str, request: Request):
        return await write(request, _plan, slug)

    @app.delete("/api/routines/{slug}/schedule")
    def end_schedule(slug: str, request: Request):
        return refuse_limited(request) or _answer(lambda: _end_plan(slug))

    @app.get("/api/routines/{slug}/file")
    def routine_file(slug: str, request: Request):
        from openprogram.extensions.skills import routines

        if (refused := refuse_limited(request)) is not None:
            return refused
        saved = routines.load(slug)
        if saved is None:
            return JSONResponse({"error": "There is no such routine.", "code": "not_found"}, status_code=404)
        name = quote(routines.file_name(saved))
        return Response(routines.file_text(saved), media_type="text/markdown; charset=utf-8", headers={
            "Content-Disposition": f"attachment; filename*=UTF-8''{name}", "Cache-Control": "no-store"})


__all__ = ["register"]
