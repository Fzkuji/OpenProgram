"""Organization -> Workspace -> Project hierarchy and SCIM v2 provisioning routes."""
from __future__ import annotations

import asyncio
import json
import re
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from openprogram.interfaces.server.rbac import authorize_route_actor
from openprogram.state.org_hierarchy import (
    PolicySpec,
    _validate_id,
    get_org_hierarchy_store,
    is_integrity_error,
    workspace_belongs_to_org,
)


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
    userName: str | None = None
    displayName: str | None = None
    emails: list[dict[str, Any]] | None = None
    active: bool | None = None
    externalId: str | None = None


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

    if not isinstance(actor, dict):
        return False
    if actor.get("speaker_kind") in SCOPED_SPEAKER_KINDS:
        return True
    scopes = actor.get("scopes")
    if scopes is None:
        # The owner carries no scope list; anyone else without one stays limited.
        return actor.get("authority_tier") != "owner"
    return "*" not in scopes


def _actor_allows_workspace(actor: dict[str, Any] | None, workspace_id: str) -> bool:
    if not _is_scoped(actor):
        return True
    assert actor is not None
    actor_ws = actor.get("workspace_id")
    if isinstance(actor_ws, str) and actor_ws:
        return actor_ws == workspace_id
    raw_ws_ids = actor.get("workspace_ids")
    if isinstance(raw_ws_ids, (list, tuple, set, frozenset)):
        return workspace_id in {str(w).strip() for w in raw_ws_ids if isinstance(w, str) and w.strip()}
    actor_org = actor.get("org_id")
    if isinstance(actor_org, str) and actor_org:
        return workspace_belongs_to_org(workspace_id, actor_org)
    return False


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


def _resolve_scim_org_id(
    actor: dict[str, Any] | None,
    request: Request,
    *,
    for_write: bool = False,
) -> tuple[str | None, JSONResponse | None]:
    raw_req_org = request.query_params.get("org_id") or request.headers.get("X-OpenProgram-Org-Id")
    req_org = str(raw_req_org).strip() if isinstance(raw_req_org, str) and raw_req_org.strip() else None
    if _is_scoped(actor):
        assert actor is not None
        actor_org = str(actor.get("org_id") or "").strip()
        if not actor_org:
            return None, JSONResponse({"error": "forbidden"}, status_code=403)
        if req_org is not None and req_org != actor_org:
            return None, JSONResponse({"error": "forbidden"}, status_code=403)
        return actor_org, None
    if req_org is not None:
        try:
            return _validate_id(req_org, "org_id"), None
        except ValueError as exc:
            return None, JSONResponse({"error": str(exc)}, status_code=400)
    return ("default" if for_write else None), None


_SCIM_SPLIT_AND_RE = re.compile(r'\s+and\s+(?=(?:[^"]*"[^"]*")*[^"]*$)', re.IGNORECASE)
_SCIM_CLAUSE_RE = re.compile(
    r'^\s*([A-Za-z][A-Za-z0-9_.]*)\s+(?:(pr)|(eq|co|sw)\s+("([^"\\]*)"|true|false|[A-Za-z0-9_.@:+-]+))\s*$',
    re.IGNORECASE,
)


def _scim_attr_value(item: Any, attr: str) -> Any:
    al = attr.lower()
    if al == "id":
        return getattr(item, "user_id", None) if hasattr(item, "user_id") else getattr(item, "group_id", None)
    if al == "username":
        return getattr(item, "user_name", None)
    if al == "externalid":
        return getattr(item, "external_id", None)
    if al == "displayname":
        return getattr(item, "display_name", None)
    if al in {"emails.value", "email"}:
        return getattr(item, "email", None)
    if al == "active":
        return getattr(item, "active", None)
    if al == "role":
        return getattr(item, "role", None)
    raise ValueError(f"unsupported SCIM filter attribute: {attr!r}")


def _apply_scim_filter(items: list[Any], filter_expr: str | None) -> list[Any]:
    expr = str(filter_expr or "").strip()
    if not expr:
        return items
    clauses = _SCIM_SPLIT_AND_RE.split(expr)
    preds: list[tuple[str, str, str | None]] = []
    for raw_clause in clauses:
        m = _SCIM_CLAUSE_RE.fullmatch(raw_clause)
        if not m:
            raise ValueError(f"invalid SCIM filter clause: {raw_clause.strip()!r}")
        attr = m.group(1)
        if m.group(2):
            preds.append((attr, "pr", None))
        else:
            op = m.group(3).lower()
            val = m.group(5) if m.group(5) is not None else m.group(4)
            preds.append((attr, op, val))

    matched: list[Any] = []
    for item in items:
        ok = True
        for attr, op, raw_target in preds:
            val = _scim_attr_value(item, attr)
            if op == "pr":
                if val is None or val == "":
                    ok = False
                    break
                continue
            target = str(raw_target or "")
            if isinstance(val, bool):
                t_low = target.lower()
                if t_low not in {"true", "false"}:
                    raise ValueError(f"invalid boolean value for {attr!r}: {target!r}")
                cand_bool = t_low == "true"
                if op != "eq" or val is not cand_bool:
                    ok = False
                    break
                continue
            val_str = "" if val is None else str(val)
            v_low, t_low = val_str.lower(), target.lower()
            if op == "eq" and v_low != t_low:
                ok = False
                break
            if op == "co" and t_low not in v_low:
                ok = False
                break
            if op == "sw" and not v_low.startswith(t_low):
                ok = False
                break
        if ok:
            matched.append(item)
    return matched


def _paginate_scim(request: Request, items: list[Any]) -> tuple[int, int, list[Any]] | JSONResponse:
    raw_start = request.query_params.get("startIndex")
    raw_count = request.query_params.get("count")
    try:
        start_index = max(1, int(raw_start)) if raw_start is not None else 1
        limit = max(0, min(1000, int(raw_count))) if raw_count is not None else None
    except ValueError:
        return JSONResponse({"error": "invalid startIndex or count pagination parameter"}, status_code=400)
    offset = start_index - 1
    sliced = items[offset : offset + limit] if limit is not None else items[offset:]
    return start_index, len(items), sliced


async def _parse_raw_json_object(request: Request) -> tuple[dict[str, Any] | None, JSONResponse | None]:
    raw = await request.body()
    try:
        body = json.loads(raw) if raw and raw.strip() else {}
    except ValueError as exc:
        return None, JSONResponse({"error": f"invalid JSON: {exc}"}, status_code=400)
    if not isinstance(body, dict):
        return None, JSONResponse({"error": "body must be a JSON object"}, status_code=400)
    return body, None


async def _parse_json(request: Request, model_cls: type[BaseModel]) -> tuple[Any | None, JSONResponse | None]:
    body, err = await _parse_raw_json_object(request)
    if err is not None:
        return None, err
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
    except Exception as exc:
        if is_integrity_error(exc):
            return JSONResponse({"error": "org already exists"}, status_code=409)
        raise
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
    except Exception as exc:
        if is_integrity_error(exc):
            return JSONResponse({"error": "workspace already exists"}, status_code=409)
        raise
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
    actor, _, err_code = authorize_route_actor(request, "workspaces:write", workspace_id=workspace_id)
    if err_code:
        return JSONResponse({"error": "unauthorized" if err_code == 401 else "forbidden"}, status_code=err_code)
    if not await asyncio.to_thread(_actor_allows_workspace, actor, workspace_id):
        return JSONResponse({"error": "forbidden"}, status_code=403)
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
    except Exception as exc:
        if is_integrity_error(exc):
            return JSONResponse({"error": "project already exists"}, status_code=409)
        raise
    return JSONResponse({"ok": True, "project": proj.to_dict()}, status_code=201)


@router.get("/api/workspaces/{workspace_id}/projects")
async def api_list_projects(workspace_id: str, request: Request):
    actor, _, err_code = authorize_route_actor(request, "workspaces:read", workspace_id=workspace_id)
    if err_code:
        return JSONResponse({"error": "unauthorized" if err_code == 401 else "forbidden"}, status_code=err_code)
    if not await asyncio.to_thread(_actor_allows_workspace, actor, workspace_id):
        return JSONResponse({"error": "forbidden"}, status_code=403)
    items = await asyncio.to_thread(_store().list_projects, workspace_id)
    return JSONResponse({"projects": [p.to_dict() for p in items]})


@router.get("/api/workspaces/{workspace_id}/effective-policy")
async def api_effective_policy(workspace_id: str, request: Request):
    actor, _, err_code = authorize_route_actor(request, "workspaces:read", workspace_id=workspace_id)
    if err_code:
        return JSONResponse({"error": "unauthorized" if err_code == 401 else "forbidden"}, status_code=err_code)
    if not await asyncio.to_thread(_actor_allows_workspace, actor, workspace_id):
        return JSONResponse({"error": "forbidden"}, status_code=403)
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


def _authorize_scim_request(request: Request, scope: str, *, for_write: bool = False) -> tuple[str | None, JSONResponse | None]:
    actor, _, err_code = authorize_route_actor(request, scope)
    if err_code:
        return None, JSONResponse({"error": "unauthorized" if err_code == 401 else "forbidden"}, status_code=err_code)
    if not _actor_allows_scim(actor):
        return None, JSONResponse({"error": "forbidden"}, status_code=403)
    return _resolve_scim_org_id(actor, request, for_write=for_write)


def _extract_scim_email(emails: list[dict[str, Any]] | None) -> str | None:
    if emails is None:
        return None
    for item in emails:
        if isinstance(item, dict) and item.get("primary") and item.get("value"):
            return str(item["value"])
    for item in emails:
        if isinstance(item, dict) and item.get("value"):
            return str(item["value"])
    return ""


@router.get("/api/scim/v2/ServiceProviderConfig")
async def api_scim_service_provider_config(request: Request):
    _, err_resp = _authorize_scim_request(request, "scim:read")
    if err_resp is not None:
        return err_resp
    return JSONResponse({
        "schemas": ["urn:ietf:params:scim:schemas:core:2.0:ServiceProviderConfig"],
        "patch": {"supported": True},
        "bulk": {"supported": False, "maxOperations": 0, "maxPayloadSize": 0},
        "filter": {"supported": True, "maxResults": 1000},
        "changePassword": {"supported": False},
        "sort": {"supported": False},
        "etag": {"supported": False},
        "authenticationSchemes": [
            {
                "type": "oauthbearertoken",
                "name": "OAuth Bearer Token",
                "description": "Authentication scheme using the OAuth Bearer Token Standard",
                "primary": True,
            }
        ],
    })


@router.get("/api/scim/v2/Schemas")
async def api_scim_schemas(request: Request):
    _, err_resp = _authorize_scim_request(request, "scim:read")
    if err_resp is not None:
        return err_resp
    resources = [
        {"id": "urn:ietf:params:scim:schemas:core:2.0:User", "name": "User", "description": "User Account"},
        {"id": "urn:ietf:params:scim:schemas:core:2.0:Group", "name": "Group", "description": "Group"},
        {
            "id": "urn:openprogram:params:scim:schemas:extension:1.0",
            "name": "OpenProgramTenantExtension",
            "description": "Organization partitioning extension for SCIM resources",
        },
    ]
    return JSONResponse({
        "schemas": ["urn:ietf:params:scim:api:messages:2.0:ListResponse"],
        "totalResults": len(resources),
        "Resources": resources,
    })


@router.get("/api/scim/v2/ResourceTypes")
async def api_scim_resource_types(request: Request):
    _, err_resp = _authorize_scim_request(request, "scim:read")
    if err_resp is not None:
        return err_resp
    resources = [
        {
            "schemas": ["urn:ietf:params:scim:schemas:core:2.0:ResourceType"],
            "id": "User",
            "name": "User",
            "endpoint": "/Users",
            "schema": "urn:ietf:params:scim:schemas:core:2.0:User",
        },
        {
            "schemas": ["urn:ietf:params:scim:schemas:core:2.0:ResourceType"],
            "id": "Group",
            "name": "Group",
            "endpoint": "/Groups",
            "schema": "urn:ietf:params:scim:schemas:core:2.0:Group",
        },
    ]
    return JSONResponse({
        "schemas": ["urn:ietf:params:scim:api:messages:2.0:ListResponse"],
        "totalResults": len(resources),
        "Resources": resources,
    })


@router.get("/api/scim/v2/Users")
async def api_scim_list_users(request: Request):
    scim_org_id, err_resp = _authorize_scim_request(request, "scim:read")
    if err_resp is not None:
        return err_resp
    users = await asyncio.to_thread(_store().list_scim_users, org_id=scim_org_id)
    try:
        filtered = _apply_scim_filter(users, request.query_params.get("filter"))
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)
    paged = _paginate_scim(request, filtered)
    if isinstance(paged, JSONResponse):
        return paged
    start_index, total_results, page_items = paged
    return JSONResponse({
        "schemas": ["urn:ietf:params:scim:api:messages:2.0:ListResponse"],
        "totalResults": total_results,
        "startIndex": start_index,
        "itemsPerPage": len(page_items),
        "Resources": [u.to_scim_dict() for u in page_items],
    })


def _handle_scim_write_error(exc: Exception, conflict_msg: str) -> JSONResponse:
    if isinstance(exc, KeyError):
        return JSONResponse({"error": "not found"}, status_code=404)
    if is_integrity_error(exc):
        return JSONResponse({"error": conflict_msg}, status_code=409)
    if isinstance(exc, ValueError):
        return JSONResponse({"error": str(exc)}, status_code=400)
    raise exc


@router.post("/api/scim/v2/Users", openapi_extra=_openapi_body(SCIMUserCreateRequest))
async def api_scim_create_user(request: Request):
    scim_org_id, err_resp = _authorize_scim_request(request, "scim:write", for_write=True)
    if err_resp is not None:
        return err_resp
    req_model, body_err = await _parse_json(request, SCIMUserCreateRequest)
    if body_err is not None:
        return body_err
    assert isinstance(req_model, SCIMUserCreateRequest)
    import uuid

    uid = str(req_model.id or f"usr_{uuid.uuid4().hex[:12]}")
    email = _extract_scim_email(req_model.emails) or ""
    try:
        user = await asyncio.to_thread(
            _store().create_scim_user,
            uid,
            req_model.userName,
            display_name=req_model.displayName,
            email=email,
            active=req_model.active,
            external_id=req_model.externalId,
            org_id=scim_org_id or "default",
        )
    except Exception as exc:
        return _handle_scim_write_error(exc, "SCIM user already exists")
    return JSONResponse(user.to_scim_dict(), status_code=201)


@router.get("/api/scim/v2/Users/{user_id}")
async def api_scim_get_user(user_id: str, request: Request):
    scim_org_id, err_resp = _authorize_scim_request(request, "scim:read")
    if err_resp is not None:
        return err_resp
    user = await asyncio.to_thread(_store().get_scim_user, user_id, org_id=scim_org_id)
    if user is None:
        return JSONResponse({"error": "not found"}, status_code=404)
    return JSONResponse(user.to_scim_dict())


@router.patch("/api/scim/v2/Users/{user_id}", openapi_extra=_openapi_body(SCIMUserUpdateRequest))
async def api_scim_update_user(user_id: str, request: Request):
    scim_org_id, err_resp = _authorize_scim_request(request, "scim:write")
    if err_resp is not None:
        return err_resp
    body, body_err = await _parse_raw_json_object(request)
    if body_err is not None:
        return body_err
    assert body is not None
    schemas = body.get("schemas") if isinstance(body.get("schemas"), list) else []
    is_patch_op = "Operations" in body or "urn:ietf:params:scim:api:messages:2.0:PatchOp" in schemas
    if is_patch_op:
        try:
            user = await asyncio.to_thread(
                _store().patch_scim_user,
                user_id,
                body.get("Operations"),
                org_id=scim_org_id,
            )
        except Exception as exc:
            return _handle_scim_write_error(exc, "SCIM user conflict")
        return JSONResponse(user.to_scim_dict())

    try:
        req_model = SCIMUserUpdateRequest.model_validate(body)
    except Exception as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)
    email = _extract_scim_email(req_model.emails)
    try:
        user = await asyncio.to_thread(
            _store().update_scim_user,
            user_id,
            user_name=req_model.userName,
            display_name=req_model.displayName,
            email=email,
            active=req_model.active,
            external_id=req_model.externalId,
            org_id=scim_org_id,
        )
    except Exception as exc:
        return _handle_scim_write_error(exc, "SCIM user conflict")
    return JSONResponse(user.to_scim_dict())


@router.put("/api/scim/v2/Users/{user_id}", openapi_extra=_openapi_body(SCIMUserCreateRequest))
async def api_scim_replace_user(user_id: str, request: Request):
    scim_org_id, err_resp = _authorize_scim_request(request, "scim:write")
    if err_resp is not None:
        return err_resp
    req_model, body_err = await _parse_json(request, SCIMUserCreateRequest)
    if body_err is not None:
        return body_err
    assert isinstance(req_model, SCIMUserCreateRequest)
    email = _extract_scim_email(req_model.emails) or ""
    try:
        user = await asyncio.to_thread(
            _store().update_scim_user,
            user_id,
            user_name=req_model.userName,
            display_name=req_model.displayName or req_model.userName,
            email=email,
            active=req_model.active,
            external_id=req_model.externalId,
            clear_external_id=req_model.externalId is None,
            org_id=scim_org_id,
        )
    except Exception as exc:
        return _handle_scim_write_error(exc, "SCIM user conflict")
    return JSONResponse(user.to_scim_dict())


@router.delete("/api/scim/v2/Users/{user_id}")
async def api_scim_delete_user(user_id: str, request: Request):
    scim_org_id, err_resp = _authorize_scim_request(request, "scim:write")
    if err_resp is not None:
        return err_resp
    removed = await asyncio.to_thread(_store().delete_scim_user, user_id, org_id=scim_org_id)
    if not removed:
        return JSONResponse({"error": "not found"}, status_code=404)
    return JSONResponse({"ok": True, "deleted": user_id})


@router.get("/api/scim/v2/Groups")
async def api_scim_list_groups(request: Request):
    scim_org_id, err_resp = _authorize_scim_request(request, "scim:read")
    if err_resp is not None:
        return err_resp
    groups = await asyncio.to_thread(_store().list_scim_groups, org_id=scim_org_id)
    try:
        filtered = _apply_scim_filter(groups, request.query_params.get("filter"))
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)
    paged = _paginate_scim(request, filtered)
    if isinstance(paged, JSONResponse):
        return paged
    start_index, total_results, page_items = paged
    return JSONResponse({
        "schemas": ["urn:ietf:params:scim:api:messages:2.0:ListResponse"],
        "totalResults": total_results,
        "startIndex": start_index,
        "itemsPerPage": len(page_items),
        "Resources": [g.to_scim_dict() for g in page_items],
    })


@router.post("/api/scim/v2/Groups", openapi_extra=_openapi_body(SCIMGroupCreateRequest))
async def api_scim_create_group(request: Request):
    scim_org_id, err_resp = _authorize_scim_request(request, "scim:write", for_write=True)
    if err_resp is not None:
        return err_resp
    req_model, body_err = await _parse_json(request, SCIMGroupCreateRequest)
    if body_err is not None:
        return body_err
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
            org_id=scim_org_id or "default",
        )
    except Exception as exc:
        return _handle_scim_write_error(exc, "SCIM group already exists")
    return JSONResponse(grp.to_scim_dict(), status_code=201)


@router.get("/api/scim/v2/Groups/{group_id}")
async def api_scim_get_group(group_id: str, request: Request):
    scim_org_id, err_resp = _authorize_scim_request(request, "scim:read")
    if err_resp is not None:
        return err_resp
    grp = await asyncio.to_thread(_store().get_scim_group, group_id, org_id=scim_org_id)
    if grp is None:
        return JSONResponse({"error": "not found"}, status_code=404)
    return JSONResponse(grp.to_scim_dict())


@router.patch("/api/scim/v2/Groups/{group_id}", openapi_extra=_openapi_body(SCIMGroupUpdateRequest))
async def api_scim_update_group(group_id: str, request: Request):
    scim_org_id, err_resp = _authorize_scim_request(request, "scim:write")
    if err_resp is not None:
        return err_resp
    body, body_err = await _parse_raw_json_object(request)
    if body_err is not None:
        return body_err
    assert body is not None
    schemas = body.get("schemas") if isinstance(body.get("schemas"), list) else []
    is_patch_op = "Operations" in body or "urn:ietf:params:scim:api:messages:2.0:PatchOp" in schemas
    if is_patch_op:
        try:
            grp = await asyncio.to_thread(
                _store().patch_scim_group,
                group_id,
                body.get("Operations"),
                org_id=scim_org_id,
            )
        except Exception as exc:
            return _handle_scim_write_error(exc, "SCIM group conflict")
        return JSONResponse(grp.to_scim_dict())

    try:
        req_model = SCIMGroupUpdateRequest.model_validate(body)
    except Exception as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)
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
            org_id=scim_org_id,
        )
    except Exception as exc:
        return _handle_scim_write_error(exc, "SCIM group conflict")
    return JSONResponse(grp.to_scim_dict())


@router.put("/api/scim/v2/Groups/{group_id}", openapi_extra=_openapi_body(SCIMGroupCreateRequest))
async def api_scim_replace_group(group_id: str, request: Request):
    scim_org_id, err_resp = _authorize_scim_request(request, "scim:write")
    if err_resp is not None:
        return err_resp
    req_model, body_err = await _parse_json(request, SCIMGroupCreateRequest)
    if body_err is not None:
        return body_err
    assert isinstance(req_model, SCIMGroupCreateRequest)
    members = [str(m.get("value")) for m in req_model.members if isinstance(m, dict) and m.get("value")]
    try:
        grp = await asyncio.to_thread(
            _store().update_scim_group,
            group_id,
            display_name=req_model.displayName,
            role=req_model.role,
            member_ids=members,
            org_id=scim_org_id,
        )
    except Exception as exc:
        return _handle_scim_write_error(exc, "SCIM group conflict")
    return JSONResponse(grp.to_scim_dict())


@router.delete("/api/scim/v2/Groups/{group_id}")
async def api_scim_delete_group(group_id: str, request: Request):
    scim_org_id, err_resp = _authorize_scim_request(request, "scim:write")
    if err_resp is not None:
        return err_resp
    removed = await asyncio.to_thread(_store().delete_scim_group, group_id, org_id=scim_org_id)
    if not removed:
        return JSONResponse({"error": "not found"}, status_code=404)
    return JSONResponse({"ok": True, "deleted": group_id})


def register(app) -> None:
    app.include_router(router)
