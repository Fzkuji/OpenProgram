"""Organization -> Workspace -> Project hierarchy and SCIM v2 provisioning routes."""
from __future__ import annotations

import asyncio
import json
import sqlite3
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from openprogram.interfaces.server.rbac import authorize_route_actor
from openprogram.state.org_hierarchy import PolicySpec, get_org_hierarchy_store


class OrgCreateRequest(BaseModel):
    org_id: str
    name: str
    policy: dict[str, Any] = Field(default_factory=dict)


class OrgUpdateRequest(BaseModel):
    policy: dict[str, Any] = Field(default_factory=dict)


class WorkspaceCreateRequest(BaseModel):
    workspace_id: str
    name: str
    policy: dict[str, Any] = Field(default_factory=dict)


class ProjectCreateRequest(BaseModel):
    project_id: str
    name: str
    policy: dict[str, Any] = Field(default_factory=dict)


class SCIMUserCreateRequest(BaseModel):
    id: str | None = None
    userName: str
    displayName: str = ""
    emails: list[dict[str, Any]] = Field(default_factory=list)
    active: bool = True
    externalId: str | None = None


class SCIMUserUpdateRequest(BaseModel):
    displayName: str | None = None
    emails: list[dict[str, Any]] | None = None
    active: bool | None = None


class SCIMGroupCreateRequest(BaseModel):
    id: str | None = None
    displayName: str
    role: str = "viewer"
    members: list[dict[str, Any]] = Field(default_factory=list)


class SCIMGroupUpdateRequest(BaseModel):
    displayName: str | None = None
    role: str | None = None
    members: list[dict[str, Any]] | None = None


def _openapi_body(model_cls: type[BaseModel]) -> dict[str, Any]:
    return {
        "requestBody": {
            "required": True,
            "content": {"application/json": {"schema": model_cls.model_json_schema()}},
        }
    }


def _store():
    return get_org_hierarchy_store()


def _is_scoped(actor: dict[str, Any] | None) -> bool:
    from openprogram.state.authority import SCOPED_SPEAKER_KINDS

    return (
        isinstance(actor, dict)
        and actor.get("speaker_kind") in SCOPED_SPEAKER_KINDS
        and "*" not in (actor.get("scopes") or ())
    )


def _actor_allows_org(actor: dict[str, Any] | None, org_id: str, *, require_org_admin: bool = False) -> bool:
    if not _is_scoped(actor):
        return True
    assert actor is not None
    actor_org = actor.get("org_id")
    actor_ws = actor.get("workspace_id")
    if isinstance(actor_org, str) and actor_org:
        return actor_org == org_id
    if isinstance(actor_ws, str) and actor_ws and not require_org_admin:
        ws = _store().get_workspace(actor_ws)
        return ws is not None and ws.org_id == org_id
    return False


def _actor_allows_scim(actor: dict[str, Any] | None) -> bool:
    if not _is_scoped(actor):
        return True
    assert actor is not None
    # SCIM directory writes/reads require an org-bound claim; workspace-only tokens without org_id are denied.
    return bool(actor.get("org_id"))


async def _parse_json(request: Request, model_cls: type[BaseModel]) -> tuple[Any | None, JSONResponse | None]:
    raw = await request.body()
    try:
        body = json.loads(raw) if raw and raw.strip() else {}
    except ValueError as exc:
        return None, JSONResponse({"error": f"invalid JSON: {exc}"}, status_code=400)
    if not isinstance(body, dict):
        return None, JSONResponse({"error": "body must be a JSON object"}, status_code=400)
    try:
        return model_cls.model_validate(body), None
    except Exception as exc:
        return None, JSONResponse({"error": str(exc)}, status_code=400)


router = APIRouter()


@router.post("/api/orgs", openapi_extra=_openapi_body(OrgCreateRequest))
async def api_create_org(request: Request):
    actor, _, err_code = authorize_route_actor(request, "orgs:write")
    if err_code:
        return JSONResponse({"error": "unauthorized" if err_code == 401 else "forbidden"}, status_code=err_code)
    req_model, err_resp = await _parse_json(request, OrgCreateRequest)
    if err_resp is not None:
        return err_resp
    assert isinstance(req_model, OrgCreateRequest)
    if _is_scoped(actor) and not _actor_allows_org(actor, req_model.org_id, require_org_admin=True):
        return JSONResponse({"error": "forbidden"}, status_code=403)
    try:
        org = await asyncio.to_thread(
            _store().create_org,
            req_model.org_id,
            req_model.name,
            policy=PolicySpec.from_dict(req_model.policy),
        )
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)
    except sqlite3.IntegrityError:
        return JSONResponse({"error": "org already exists"}, status_code=409)
    return JSONResponse({"ok": True, "org": org.to_dict()}, status_code=201)


@router.get("/api/orgs")
async def api_list_orgs(request: Request):
    actor, _, err_code = authorize_route_actor(request, "orgs:read")
    if err_code:
        return JSONResponse({"error": "unauthorized" if err_code == 401 else "forbidden"}, status_code=err_code)
    orgs = await asyncio.to_thread(_store().list_orgs)
    if _is_scoped(actor):
        orgs = [o for o in orgs if _actor_allows_org(actor, o.org_id)]
    return JSONResponse({"orgs": [o.to_dict() for o in orgs]})


@router.patch("/api/orgs/{org_id}", openapi_extra=_openapi_body(OrgUpdateRequest))
async def api_update_org(org_id: str, request: Request):
    actor, _, err_code = authorize_route_actor(request, "orgs:write")
    if err_code:
        return JSONResponse({"error": "unauthorized" if err_code == 401 else "forbidden"}, status_code=err_code)
    if not _actor_allows_org(actor, org_id, require_org_admin=True):
        return JSONResponse({"error": "forbidden"}, status_code=403)
    req_model, err_resp = await _parse_json(request, OrgUpdateRequest)
    if err_resp is not None:
        return err_resp
    assert isinstance(req_model, OrgUpdateRequest)
    try:
        org = await asyncio.to_thread(
            _store().update_org_policy,
            org_id,
            PolicySpec.from_dict(req_model.policy),
        )
    except KeyError:
        return JSONResponse({"error": "org not found"}, status_code=404)
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)
    return JSONResponse({"ok": True, "org": org.to_dict()})


@router.post("/api/orgs/{org_id}/workspaces", openapi_extra=_openapi_body(WorkspaceCreateRequest))
async def api_create_workspace(org_id: str, request: Request):
    req_model, err_resp = await _parse_json(request, WorkspaceCreateRequest)
    if err_resp is not None:
        return err_resp
    assert isinstance(req_model, WorkspaceCreateRequest)
    actor, _, err_code = authorize_route_actor(request, "workspaces:write", workspace_id=req_model.workspace_id)
    if err_code:
        return JSONResponse({"error": "unauthorized" if err_code == 401 else "forbidden"}, status_code=err_code)
    if _is_scoped(actor) and not _actor_allows_org(actor, org_id, require_org_admin=False):
        return JSONResponse({"error": "forbidden"}, status_code=403)
    try:
        ws = await asyncio.to_thread(
            _store().create_workspace,
            req_model.workspace_id,
            org_id,
            req_model.name,
            policy=PolicySpec.from_dict(req_model.policy),
        )
    except KeyError:
        return JSONResponse({"error": "org not found"}, status_code=404)
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)
    except sqlite3.IntegrityError:
        return JSONResponse({"error": "workspace already exists"}, status_code=409)
    return JSONResponse({"ok": True, "workspace": ws.to_dict()}, status_code=201)


@router.get("/api/orgs/{org_id}/workspaces")
async def api_list_workspaces(org_id: str, request: Request):
    actor, _, err_code = authorize_route_actor(request, "workspaces:read")
    if err_code:
        return JSONResponse({"error": "unauthorized" if err_code == 401 else "forbidden"}, status_code=err_code)
    if not _actor_allows_org(actor, org_id):
        return JSONResponse({"error": "forbidden"}, status_code=403)
    items = await asyncio.to_thread(_store().list_workspaces, org_id)
    if _is_scoped(actor):
        actor_ws = actor.get("workspace_id") if isinstance(actor, dict) else None
        if isinstance(actor_ws, str) and actor_ws:
            items = [w for w in items if w.workspace_id == actor_ws]
    return JSONResponse({"workspaces": [w.to_dict() for w in items]})


@router.post("/api/workspaces/{workspace_id}/projects", openapi_extra=_openapi_body(ProjectCreateRequest))
async def api_create_project(workspace_id: str, request: Request):
    _, _, err_code = authorize_route_actor(request, "workspaces:write", workspace_id=workspace_id)
    if err_code:
        return JSONResponse({"error": "unauthorized" if err_code == 401 else "forbidden"}, status_code=err_code)
    req_model, err_resp = await _parse_json(request, ProjectCreateRequest)
    if err_resp is not None:
        return err_resp
    assert isinstance(req_model, ProjectCreateRequest)
    try:
        proj = await asyncio.to_thread(
            _store().create_project,
            req_model.project_id,
            workspace_id,
            req_model.name,
            policy=PolicySpec.from_dict(req_model.policy),
        )
    except KeyError:
        return JSONResponse({"error": "workspace not found"}, status_code=404)
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)
    except sqlite3.IntegrityError:
        return JSONResponse({"error": "project already exists"}, status_code=409)
    return JSONResponse({"ok": True, "project": proj.to_dict()}, status_code=201)


@router.get("/api/workspaces/{workspace_id}/projects")
async def api_list_projects(workspace_id: str, request: Request):
    _, _, err_code = authorize_route_actor(request, "workspaces:read", workspace_id=workspace_id)
    if err_code:
        return JSONResponse({"error": "unauthorized" if err_code == 401 else "forbidden"}, status_code=err_code)
    items = await asyncio.to_thread(_store().list_projects, workspace_id)
    return JSONResponse({"projects": [p.to_dict() for p in items]})


@router.get("/api/workspaces/{workspace_id}/effective-policy")
async def api_effective_policy(workspace_id: str, request: Request):
    _, _, err_code = authorize_route_actor(request, "workspaces:read", workspace_id=workspace_id)
    if err_code:
        return JSONResponse({"error": "unauthorized" if err_code == 401 else "forbidden"}, status_code=err_code)
    project_id = request.query_params.get("project_id") or None
    try:
        policy = await asyncio.to_thread(
            _store().resolve_policy,
            workspace_id=workspace_id,
            project_id=project_id,
        )
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)
    return JSONResponse({"policy": policy.to_dict()})


@router.get("/api/scim/v2/Users")
async def api_scim_list_users(request: Request):
    actor, _, err_code = authorize_route_actor(request, "scim:read")
    if err_code:
        return JSONResponse({"error": "unauthorized" if err_code == 401 else "forbidden"}, status_code=err_code)
    if not _actor_allows_scim(actor):
        return JSONResponse({"error": "forbidden"}, status_code=403)
    users = await asyncio.to_thread(_store().list_scim_users)
    return JSONResponse({
        "schemas": ["urn:ietf:params:scim:api:messages:2.0:ListResponse"],
        "totalResults": len(users),
        "Resources": [u.to_scim_dict() for u in users],
    })


@router.post("/api/scim/v2/Users", openapi_extra=_openapi_body(SCIMUserCreateRequest))
async def api_scim_create_user(request: Request):
    actor, _, err_code = authorize_route_actor(request, "scim:write")
    if err_code:
        return JSONResponse({"error": "unauthorized" if err_code == 401 else "forbidden"}, status_code=err_code)
    if not _actor_allows_scim(actor):
        return JSONResponse({"error": "forbidden"}, status_code=403)
    req_model, err_resp = await _parse_json(request, SCIMUserCreateRequest)
    if err_resp is not None:
        return err_resp
    assert isinstance(req_model, SCIMUserCreateRequest)
    import uuid

    uid = str(req_model.id or f"usr_{uuid.uuid4().hex[:12]}")
    email = ""
    for item in req_model.emails:
        if isinstance(item, dict) and item.get("value"):
            email = str(item["value"])
            break
    try:
        user = await asyncio.to_thread(
            _store().create_scim_user,
            uid,
            req_model.userName,
            display_name=req_model.displayName,
            email=email,
            active=req_model.active,
            external_id=req_model.externalId,
        )
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)
    except sqlite3.IntegrityError:
        return JSONResponse({"error": "SCIM user already exists"}, status_code=409)
    return JSONResponse(user.to_scim_dict(), status_code=201)


@router.get("/api/scim/v2/Users/{user_id}")
async def api_scim_get_user(user_id: str, request: Request):
    actor, _, err_code = authorize_route_actor(request, "scim:read")
    if err_code:
        return JSONResponse({"error": "unauthorized" if err_code == 401 else "forbidden"}, status_code=err_code)
    if not _actor_allows_scim(actor):
        return JSONResponse({"error": "forbidden"}, status_code=403)
    user = await asyncio.to_thread(_store().get_scim_user, user_id)
    if user is None:
        return JSONResponse({"error": "not found"}, status_code=404)
    return JSONResponse(user.to_scim_dict())


@router.patch("/api/scim/v2/Users/{user_id}", openapi_extra=_openapi_body(SCIMUserUpdateRequest))
async def api_scim_update_user(user_id: str, request: Request):
    actor, _, err_code = authorize_route_actor(request, "scim:write")
    if err_code:
        return JSONResponse({"error": "unauthorized" if err_code == 401 else "forbidden"}, status_code=err_code)
    if not _actor_allows_scim(actor):
        return JSONResponse({"error": "forbidden"}, status_code=403)
    req_model, err_resp = await _parse_json(request, SCIMUserUpdateRequest)
    if err_resp is not None:
        return err_resp
    assert isinstance(req_model, SCIMUserUpdateRequest)
    email = None
    if req_model.emails is not None:
        email = ""
        for item in req_model.emails:
            if isinstance(item, dict) and item.get("value"):
                email = str(item["value"])
                break
    try:
        user = await asyncio.to_thread(
            _store().update_scim_user,
            user_id,
            display_name=req_model.displayName,
            email=email,
            active=req_model.active,
        )
    except KeyError:
        return JSONResponse({"error": "not found"}, status_code=404)
    return JSONResponse(user.to_scim_dict())


@router.delete("/api/scim/v2/Users/{user_id}")
async def api_scim_delete_user(user_id: str, request: Request):
    actor, _, err_code = authorize_route_actor(request, "scim:write")
    if err_code:
        return JSONResponse({"error": "unauthorized" if err_code == 401 else "forbidden"}, status_code=err_code)
    if not _actor_allows_scim(actor):
        return JSONResponse({"error": "forbidden"}, status_code=403)
    removed = await asyncio.to_thread(_store().delete_scim_user, user_id)
    if not removed:
        return JSONResponse({"error": "not found"}, status_code=404)
    return JSONResponse({"ok": True, "deleted": user_id})


@router.get("/api/scim/v2/Groups")
async def api_scim_list_groups(request: Request):
    actor, _, err_code = authorize_route_actor(request, "scim:read")
    if err_code:
        return JSONResponse({"error": "unauthorized" if err_code == 401 else "forbidden"}, status_code=err_code)
    if not _actor_allows_scim(actor):
        return JSONResponse({"error": "forbidden"}, status_code=403)
    groups = await asyncio.to_thread(_store().list_scim_groups)
    return JSONResponse({
        "schemas": ["urn:ietf:params:scim:api:messages:2.0:ListResponse"],
        "totalResults": len(groups),
        "Resources": [g.to_scim_dict() for g in groups],
    })


@router.post("/api/scim/v2/Groups", openapi_extra=_openapi_body(SCIMGroupCreateRequest))
async def api_scim_create_group(request: Request):
    actor, _, err_code = authorize_route_actor(request, "scim:write")
    if err_code:
        return JSONResponse({"error": "unauthorized" if err_code == 401 else "forbidden"}, status_code=err_code)
    if not _actor_allows_scim(actor):
        return JSONResponse({"error": "forbidden"}, status_code=403)
    req_model, err_resp = await _parse_json(request, SCIMGroupCreateRequest)
    if err_resp is not None:
        return err_resp
    assert isinstance(req_model, SCIMGroupCreateRequest)
    import uuid

    gid = str(req_model.id or f"grp_{uuid.uuid4().hex[:12]}")
    member_ids = [str(m.get("value")) for m in req_model.members if isinstance(m, dict) and m.get("value")]
    try:
        grp = await asyncio.to_thread(
            _store().create_scim_group,
            gid,
            req_model.displayName,
            role=req_model.role,
            member_ids=member_ids,
        )
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)
    except sqlite3.IntegrityError:
        return JSONResponse({"error": "SCIM group already exists"}, status_code=409)
    return JSONResponse(grp.to_scim_dict(), status_code=201)


@router.get("/api/scim/v2/Groups/{group_id}")
async def api_scim_get_group(group_id: str, request: Request):
    actor, _, err_code = authorize_route_actor(request, "scim:read")
    if err_code:
        return JSONResponse({"error": "unauthorized" if err_code == 401 else "forbidden"}, status_code=err_code)
    if not _actor_allows_scim(actor):
        return JSONResponse({"error": "forbidden"}, status_code=403)
    grp = await asyncio.to_thread(_store().get_scim_group, group_id)
    if grp is None:
        return JSONResponse({"error": "not found"}, status_code=404)
    return JSONResponse(grp.to_scim_dict())


@router.patch("/api/scim/v2/Groups/{group_id}", openapi_extra=_openapi_body(SCIMGroupUpdateRequest))
async def api_scim_update_group(group_id: str, request: Request):
    actor, _, err_code = authorize_route_actor(request, "scim:write")
    if err_code:
        return JSONResponse({"error": "unauthorized" if err_code == 401 else "forbidden"}, status_code=err_code)
    if not _actor_allows_scim(actor):
        return JSONResponse({"error": "forbidden"}, status_code=403)
    req_model, err_resp = await _parse_json(request, SCIMGroupUpdateRequest)
    if err_resp is not None:
        return err_resp
    assert isinstance(req_model, SCIMGroupUpdateRequest)
    members = (
        [str(m.get("value")) for m in req_model.members if isinstance(m, dict) and m.get("value")]
        if req_model.members is not None
        else None
    )
    try:
        grp = await asyncio.to_thread(
            _store().update_scim_group,
            group_id,
            display_name=req_model.displayName,
            role=req_model.role,
            member_ids=members,
        )
    except KeyError:
        return JSONResponse({"error": "not found"}, status_code=404)
    return JSONResponse(grp.to_scim_dict())


@router.delete("/api/scim/v2/Groups/{group_id}")
async def api_scim_delete_group(group_id: str, request: Request):
    actor, _, err_code = authorize_route_actor(request, "scim:write")
    if err_code:
        return JSONResponse({"error": "unauthorized" if err_code == 401 else "forbidden"}, status_code=err_code)
    if not _actor_allows_scim(actor):
        return JSONResponse({"error": "forbidden"}, status_code=403)
    removed = await asyncio.to_thread(_store().delete_scim_group, group_id)
    if not removed:
        return JSONResponse({"error": "not found"}, status_code=404)
    return JSONResponse({"ok": True, "deleted": group_id})


def register(app) -> None:
    app.include_router(router)
