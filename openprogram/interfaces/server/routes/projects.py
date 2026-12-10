"""Project logo capability, serving, and AI generation HTTP routes."""
from __future__ import annotations

import asyncio
import json
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response

from openprogram.operations.project_logo import (
    ProjectLogoError,
    auto_generate_enabled,
    available_image_models,
    default_image_model,
    generate_missing_project_logos,
    generate_project_logo,
    generating_project_ids,
    logo_capabilities_summary,
)
from openprogram.operations import project_logo as _project_logo_mod
from openprogram.state.store.project import project_store


async def _json_body(request: Request) -> dict[str, Any]:
    raw = await request.body()
    if not raw or not raw.strip():
        return {}
    try:
        parsed = json.loads(raw)
    except ValueError as exc:
        raise ValueError(f"invalid JSON body: {exc}") from exc
    if not isinstance(parsed, dict):
        raise ValueError("request body must be a JSON object")
    return parsed


def register(app) -> None:
    router = APIRouter()

    @router.get("/api/projects/logo-capabilities")
    async def get_logo_capabilities():
        if (
            available_image_models is _project_logo_mod.available_image_models
            and default_image_model is _project_logo_mod.default_image_model
            and auto_generate_enabled is _project_logo_mod.auto_generate_enabled
            and generating_project_ids is _project_logo_mod.generating_project_ids
        ):
            content = await asyncio.to_thread(logo_capabilities_summary)
        else:
            models = await asyncio.to_thread(available_image_models)
            default_model = await asyncio.to_thread(default_image_model)
            content = {
                "available": bool(default_model),
                "default_model": default_model,
                "models": models,
                "auto_generate": await asyncio.to_thread(auto_generate_enabled),
                "generating": generating_project_ids(),
            }
        return JSONResponse(
            content=content,
            headers={"Cache-Control": "no-store"},
        )

    @router.post("/api/projects/logos/generate-all")
    async def post_generate_all_logos(request: Request):
        try:
            body = await _json_body(request)
        except ValueError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)

        model = body.get("model")
        if model is not None and not isinstance(model, str):
            return JSONResponse({"ok": False, "error": "model must be a string"}, status_code=400)
        overwrite = body.get("overwrite", False)
        if not isinstance(overwrite, bool):
            return JSONResponse({"ok": False, "error": "overwrite must be a boolean"}, status_code=400)

        from openprogram.interfaces.server.websocket_actions.project import _projects_changed

        try:
            summary = await generate_missing_project_logos(
                model=model,
                overwrite=overwrite,
                on_project_done=_projects_changed,
            )
            return JSONResponse(summary)
        except ProjectLogoError as exc:
            return JSONResponse(
                {"ok": False, "error": str(exc), "code": exc.code},
                status_code=exc.status_code,
            )

    @router.get("/api/projects/{project_id}/logo")
    async def get_project_logo(project_id: str, v: str = ""):
        found = await asyncio.to_thread(project_store.read_project_logo, project_id)
        if found is None:
            return JSONResponse({"error": "project logo not found"}, status_code=404)
        data, mime, version = found
        cache_control = (
            "private, max-age=31536000, immutable"
            if v and v == version
            else "private, no-cache"
        )
        return Response(
            content=data,
            media_type=mime,
            headers={
                "X-Content-Type-Options": "nosniff",
                "Content-Security-Policy": "sandbox",
                "ETag": f'"{version}"',
                "Cache-Control": cache_control,
            },
        )

    @router.post("/api/projects/{project_id}/logo/generate")
    async def post_generate_project_logo(project_id: str, request: Request):
        try:
            body = await _json_body(request)
        except ValueError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)

        model = body.get("model")
        hint = body.get("hint")
        if model is not None and not isinstance(model, str):
            return JSONResponse({"ok": False, "error": "model must be a string"}, status_code=400)
        if hint is not None and not isinstance(hint, str):
            return JSONResponse({"ok": False, "error": "hint must be a string"}, status_code=400)

        from openprogram.interfaces.server.websocket_actions.project import (
            _project_dict,
            _projects_changed,
        )

        try:
            result = await generate_project_logo(
                project_id,
                model=model,
                hint=(hint or "")[:240],
            )
        except ProjectLogoError as exc:
            return JSONResponse(
                {"ok": False, "error": str(exc), "code": exc.code},
                status_code=exc.status_code,
            )

        _projects_changed(project_id)
        updated = await asyncio.to_thread(project_store.get_project, project_id)
        payload = {**result}
        if updated is not None:
            payload["project"] = _project_dict(updated)
        return JSONResponse(payload)

    @router.delete("/api/projects/{project_id}/logo")
    async def delete_project_logo(project_id: str):
        from openprogram.interfaces.server.websocket_actions.project import (
            _project_dict,
            _projects_changed,
        )

        try:
            updated = await asyncio.to_thread(project_store.clear_project_logo, project_id)
        except ValueError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=404)

        _projects_changed(project_id)
        return JSONResponse({"ok": True, "project": _project_dict(updated)})

    app.include_router(router)


__all__ = ["register"]
