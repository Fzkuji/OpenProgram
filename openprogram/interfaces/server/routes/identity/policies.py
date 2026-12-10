"""REST API for declarative ABAC Policy-as-Code rules and dry-run evaluation."""
from __future__ import annotations

import asyncio
import json
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from openprogram.interfaces.server.rbac import authorize_route_actor
from openprogram.state.abac_policy import get_abac_policy_engine
from openprogram.state.authority import SCOPED_SPEAKER_KINDS


def _caller_context(actor: dict[str, Any] | None) -> tuple[str, str | None, bool]:
    if not isinstance(actor, dict) or not actor:
        return "default", None, True
    ws = actor.get("workspace_id")
    clean_ws = str(ws).strip() if isinstance(ws, str) and ws.strip() else "default"
    org = actor.get("org_id")
    clean_org = str(org).strip() if isinstance(org, str) and org.strip() else None
    scopes = set(actor.get("scopes") or ())
    unrestricted = (
        actor.get("authority_tier") == "owner"
        and actor.get("speaker_kind") not in SCOPED_SPEAKER_KINDS
    ) or ("*" in scopes)
    return clean_ws, clean_org, unrestricted


async def _json_body(request: Request) -> dict[str, Any]:
    raw = await request.body()
    if not raw or not raw.strip():
        return {}
    obj = json.loads(raw)
    if not isinstance(obj, dict):
        raise ValueError("body must be a JSON object")
    return obj


def _auth_err(err_code: int) -> JSONResponse:
    return JSONResponse(
        {"error": "unauthorized" if err_code == 401 else "forbidden"},
        status_code=401 if err_code == 401 else 403,
    )


def register(app) -> None:
    """Register ``/api/policies`` declarative ABAC policy management & simulation endpoints."""
    router = APIRouter()

    @router.post("/api/policies")
    async def upsert_policy_route(request: Request):
        actor, _session, err_code = authorize_route_actor(request, "policies:write")
        if err_code or actor is None:
            return _auth_err(err_code or 401)
        ws, org, unrestricted = _caller_context(actor)
        try:
            body = await _json_body(request)
        except Exception as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

        target_ws = body.get("workspace_id")
        if isinstance(target_ws, str) and target_ws.strip():
            req_ws = target_ws.strip()
            if req_ws == "*" and not unrestricted:
                return JSONResponse({"error": "global ABAC policies require unrestricted owner scope"}, status_code=403)
            if not unrestricted and req_ws != ws:
                return JSONResponse({"error": "forbidden"}, status_code=403)
            ws = req_ws

        req_org = body.get("org_id")
        clean_req_org = str(req_org).strip() if isinstance(req_org, str) and req_org.strip() else None
        if not unrestricted:
            if clean_req_org is not None and clean_req_org != org:
                return JSONResponse({"error": "forbidden"}, status_code=403)
            eff_org = org
        else:
            eff_org = clean_req_org if clean_req_org is not None else org

        try:
            policy = await asyncio.to_thread(
                get_abac_policy_engine().upsert_policy,
                policy_id=body.get("policy_id"),
                workspace_id=ws,
                org_id=eff_org,
                name=str(body.get("name") or ""),
                effect=str(body.get("effect") or ""),
                conditions=body.get("conditions"),
                priority=int(body.get("priority", 100)),
                enabled=bool(body.get("enabled", True)),
                reason=str(body["reason"]) if body.get("reason") is not None else None,
            )
            return JSONResponse({"policy": policy})
        except PermissionError as exc:
            return JSONResponse({"error": str(exc)}, status_code=403)
        except (TypeError, ValueError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

    @router.get("/api/policies")
    async def list_policies_route(request: Request, workspace_id: str | None = None, include_global: bool = True):
        actor, _session, err_code = authorize_route_actor(request, "policies:read")
        if err_code or actor is None:
            return _auth_err(err_code or 401)
        ws, org, unrestricted = _caller_context(actor)
        eff_ws = workspace_id.strip() if isinstance(workspace_id, str) and workspace_id.strip() else None
        if not unrestricted:
            if eff_ws is not None and eff_ws != ws:
                return JSONResponse({"error": "forbidden"}, status_code=403)
            eff_ws = ws
        rows = await asyncio.to_thread(
            get_abac_policy_engine().list_policies,
            workspace_id=eff_ws,
            org_id=None if unrestricted else org,
            include_global=bool(include_global),
        )
        return JSONResponse({"policies": rows})

    @router.post("/api/policies/evaluate")
    async def evaluate_policies_route(request: Request):
        actor, _session, err_code = authorize_route_actor(request, "policies:read")
        if err_code or actor is None:
            return _auth_err(err_code or 401)
        ws, org, unrestricted = _caller_context(actor)
        try:
            body = await _json_body(request)
        except Exception as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        req_ws = body.get("workspace_id")
        if isinstance(req_ws, str) and req_ws.strip():
            if not unrestricted and req_ws.strip() != ws:
                return JSONResponse({"error": "forbidden"}, status_code=403)
            ws = req_ws.strip()
        raw_eval_actor = body.get("actor") if isinstance(body.get("actor"), dict) else actor
        eval_actor = dict(raw_eval_actor) if isinstance(raw_eval_actor, dict) else {}
        if not unrestricted:
            eval_actor["workspace_id"] = ws
            eval_actor["org_id"] = org
        if "groups" not in eval_actor and isinstance(actor, dict) and actor.get("groups"):
            eval_actor["groups"] = list(actor.get("groups") or ())
        action = str(body.get("action") or "").strip()
        if not action:
            return JSONResponse({"error": "action is required"}, status_code=400)
        res = await asyncio.to_thread(
            get_abac_policy_engine().simulate,
            actor=eval_actor,
            action=action,
            resource=body.get("resource") if isinstance(body.get("resource"), dict) else {},
            context=body.get("context") if isinstance(body.get("context"), dict) else {},
            workspace_id=ws,
            org_id=org,
            allow_actor_org_fallback=unrestricted,
        )
        return JSONResponse(res)

    @router.delete("/api/policies/{policy_id}")
    async def delete_policy_route(policy_id: str, request: Request):
        actor, _session, err_code = authorize_route_actor(request, "policies:write")
        if err_code or actor is None:
            return _auth_err(err_code or 401)
        ws, _org, unrestricted = _caller_context(actor)
        deleted = await asyncio.to_thread(
            get_abac_policy_engine().delete_policy,
            policy_id,
            workspace_id=None if unrestricted else ws,
        )
        if not deleted:
            return JSONResponse({"error": "policy_not_found"}, status_code=404)
        return JSONResponse({"deleted": True, "policy_id": policy_id})

    app.include_router(router)


__all__ = ["register"]
