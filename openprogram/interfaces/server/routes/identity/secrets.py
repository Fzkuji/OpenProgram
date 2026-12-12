"""Runtime SecretVault CRUD routes returning metadata only (never plaintext)."""
from __future__ import annotations

import asyncio
import json
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from openprogram.interfaces.server.rbac import authorize_route_actor
from openprogram.state.secrets.vault import get_secret_vault


class SecretWriteRequest(BaseModel):
    scope_type: str
    scope_id: str
    name: str
    value: str
    env_name: str | None = None
    description: str = ""


def _openapi_body(model_cls: type[BaseModel]) -> dict[str, Any]:
    return {
        "requestBody": {
            "required": True,
            "content": {"application/json": {"schema": model_cls.model_json_schema()}},
        }
    }


def _is_scoped(actor: dict[str, Any] | None) -> bool:
    from openprogram.state.authority import SCOPED_SPEAKER_KINDS

    return (
        isinstance(actor, dict)
        and actor.get("speaker_kind") in SCOPED_SPEAKER_KINDS
        and "*" not in (actor.get("scopes") or ())
    )


def _scope_workspace(scope_type: str, scope_id: str, actor: dict[str, Any] | None) -> tuple[str | None, bool]:
    """Return (workspace_id_for_auth, allowed_for_non_wildcard)."""
    st = str(scope_type or "").strip().lower()
    sid = str(scope_id or "").strip()
    if st == "workspace":
        return sid, True
    if not _is_scoped(actor):
        return None, True
    assert actor is not None
    actor_ws = actor.get("workspace_id")
    actor_org = actor.get("org_id")
    if st == "org":
        # Only org-level scoped tokens (with matching org_id and no narrower workspace lock) may manage org secrets.
        return None, bool(isinstance(actor_org, str) and actor_org == sid and not actor_ws)
    if st == "project":
        from openprogram.state.org_hierarchy import get_org_hierarchy_store

        proj = get_org_hierarchy_store().get_project(sid)
        if proj is None:
            return None, False
        if isinstance(actor_ws, str) and actor_ws and proj.workspace_id != actor_ws:
            return None, False
        if isinstance(actor_org, str) and actor_org and proj.org_id != actor_org:
            return None, False
        return proj.workspace_id, True
    return None, True


router = APIRouter()


@router.post("/api/secrets", openapi_extra=_openapi_body(SecretWriteRequest))
async def api_set_secret(request: Request):
    raw = await request.body()
    try:
        body = json.loads(raw) if raw and raw.strip() else {}
    except ValueError as exc:
        return JSONResponse({"error": f"invalid JSON: {exc}"}, status_code=400)
    if not isinstance(body, dict):
        return JSONResponse({"error": "body must be a JSON object"}, status_code=400)
    try:
        req_model = SecretWriteRequest.model_validate(body)
    except Exception as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)

    ws_param = req_model.scope_id if str(req_model.scope_type).strip().lower() == "workspace" else None
    actor, _, err_code = authorize_route_actor(request, "secrets:write", workspace_id=ws_param)
    if err_code:
        return JSONResponse({"error": "unauthorized" if err_code == 401 else "forbidden"}, status_code=err_code)
    _, allowed = _scope_workspace(req_model.scope_type, req_model.scope_id, actor)
    if not allowed:
        return JSONResponse({"error": "forbidden"}, status_code=403)
    if str(req_model.name or "").strip().upper().startswith("MESH_INF_TOK_"):
        return JSONResponse({"error": "reserved mesh inference secret name"}, status_code=403)
    try:
        meta = await asyncio.to_thread(
            get_secret_vault().set_secret,
            req_model.scope_type,
            req_model.scope_id,
            req_model.name,
            req_model.value,
            env_name=req_model.env_name,
            description=req_model.description,
        )
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)
    return JSONResponse({"ok": True, "secret": meta.to_dict()}, status_code=201)


@router.get("/api/secrets")
async def api_list_secrets(request: Request):
    scope_type = request.query_params.get("scope_type")
    scope_id = request.query_params.get("scope_id")
    ws_param = scope_id if (scope_type or "").strip().lower() == "workspace" and scope_id else None
    actor, _, err_code = authorize_route_actor(request, "secrets:read", workspace_id=ws_param)
    if err_code:
        return JSONResponse({"error": "unauthorized" if err_code == 401 else "forbidden"}, status_code=err_code)
    if _is_scoped(actor):
        assert actor is not None
        actor_ws = actor.get("workspace_id")
        if scope_type is not None:
            if not scope_id:
                return JSONResponse({"error": "forbidden"}, status_code=403)
            _, allowed = _scope_workspace(scope_type, scope_id, actor)
            if not allowed:
                return JSONResponse({"error": "forbidden"}, status_code=403)
        elif isinstance(actor_ws, str) and actor_ws:
            scope_type = "workspace"
            scope_id = actor_ws
        else:
            return JSONResponse({"error": "forbidden"}, status_code=403)
    try:
        items = await asyncio.to_thread(
            get_secret_vault().list_secrets,
            scope_type=scope_type,
            scope_id=scope_id,
        )
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)
    return JSONResponse({"secrets": [m.to_dict() for m in items]})


@router.delete("/api/secrets/{scope_type}/{scope_id}/{name}")
async def api_delete_secret(scope_type: str, scope_id: str, name: str, request: Request):
    ws_param = scope_id if scope_type.strip().lower() == "workspace" else None
    actor, _, err_code = authorize_route_actor(request, "secrets:write", workspace_id=ws_param)
    if err_code:
        return JSONResponse({"error": "unauthorized" if err_code == 401 else "forbidden"}, status_code=err_code)
    _, allowed = _scope_workspace(scope_type, scope_id, actor)
    if not allowed:
        return JSONResponse({"error": "forbidden"}, status_code=403)
    try:
        removed = await asyncio.to_thread(
            get_secret_vault().delete_secret,
            scope_type,
            scope_id,
            name,
        )
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)
    if not removed:
        return JSONResponse({"error": "not found"}, status_code=404)
    return JSONResponse({"ok": True, "deleted": name})


def register(app) -> None:
    app.include_router(router)
