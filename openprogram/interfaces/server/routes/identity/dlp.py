"""REST CRUD & dry-run endpoints for tenant/org/global Data Loss Prevention policies."""
from __future__ import annotations

import asyncio
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from openprogram.interfaces.server.rbac import authorize_route_actor
from openprogram.state.authority import SCOPED_SPEAKER_KINDS
from openprogram.state.safeguards.dlp import DLPPolicy, get_anomaly_detector, get_dlp_engine
from openprogram.state.org_hierarchy import workspace_belongs_to_org

router = APIRouter()


def _is_scoped(actor: dict[str, Any] | None) -> bool:
    return (
        isinstance(actor, dict)
        and actor.get("speaker_kind") in SCOPED_SPEAKER_KINDS
        and "*" not in (actor.get("scopes") or ())
    )


def _resolve_scope(
    scope_type: str,
    scope_id: str,
    actor: dict[str, Any] | None,
) -> tuple[str | None, str | None, str | None, bool]:
    """Return ``(org_id, workspace_id, rbac_ws, allowed)``."""
    st = str(scope_type or "workspace").strip().lower()
    sid = str(scope_id or "").strip()
    if st not in {"global", "org", "workspace"}:
        return None, None, None, False
    if st == "workspace":
        eff_sid = sid or (str((actor or {}).get("workspace_id") or "") or "default")
        if _is_scoped(actor):
            actor_ws = (actor or {}).get("workspace_id")
            actor_org = (actor or {}).get("org_id")
            if isinstance(actor_ws, str) and actor_ws:
                if actor_ws != eff_sid:
                    return None, None, eff_sid, False
            elif isinstance(actor_org, str) and actor_org:
                if not workspace_belongs_to_org(eff_sid, actor_org):
                    return None, None, eff_sid, False
            else:
                return None, None, eff_sid, False
        return None, eff_sid, eff_sid, True
    if st == "org":
        if not sid:
            sid = str((actor or {}).get("org_id") or "").strip()
        if not sid:
            return None, None, None, False
        if _is_scoped(actor):
            actor_org = (actor or {}).get("org_id")
            actor_ws = (actor or {}).get("workspace_id")
            if not (isinstance(actor_org, str) and actor_org == sid and not actor_ws):
                return sid, None, None, False
        return sid, None, None, True
    # global scope: unrestricted owner/admin only
    if _is_scoped(actor):
        return None, None, None, False
    return None, None, None, True


@router.get("/api/identity/dlp")
async def get_dlp_policies(
    request: Request,
    scope_type: str = "workspace",
    scope_id: str = "",
):
    req_ws = scope_id.strip() if scope_type == "workspace" and scope_id.strip() else None
    actor, _, err_code = authorize_route_actor(request, "dlp:read", workspace_id=req_ws)
    if err_code:
        return JSONResponse({"error": "unauthorized" if err_code == 401 else "forbidden"}, status_code=err_code)

    org_id, ws_id, _rbac_ws, allowed = _resolve_scope(scope_type, scope_id, actor)
    if not allowed:
        return JSONResponse({"error": "forbidden"}, status_code=403)

    engine = get_dlp_engine()
    if _is_scoped(actor):
        eff_ws = str((actor or {}).get("workspace_id") or ws_id or "default")
        eff_org = (actor or {}).get("org_id") if isinstance((actor or {}).get("org_id"), str) else org_id
        policies = await asyncio.to_thread(engine.list_policies, org_id=eff_org, workspace_id=eff_ws if scope_type == "workspace" else None)
        effective = (await asyncio.to_thread(engine.get_policy, org_id=eff_org, workspace_id=eff_ws if scope_type == "workspace" else None)).to_dict()
    else:
        policies = await asyncio.to_thread(engine.list_policies, org_id=org_id, workspace_id=ws_id)
        effective = (await asyncio.to_thread(engine.get_policy, org_id=org_id, workspace_id=ws_id)).to_dict()
    return JSONResponse({"policies": policies, "effective": effective})


@router.put("/api/identity/dlp")
async def put_dlp_policy(request: Request):
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "invalid_json"}, status_code=400)
    if not isinstance(body, dict):
        return JSONResponse({"error": "body_must_be_object"}, status_code=400)

    scope_type = str(body.get("scope_type") or "workspace").strip().lower()
    scope_id = str(body.get("scope_id") or "").strip()
    req_ws = scope_id if scope_type == "workspace" and scope_id else None
    actor, _, err_code = authorize_route_actor(request, "dlp:write", workspace_id=req_ws)
    if err_code:
        return JSONResponse({"error": "unauthorized" if err_code == 401 else "forbidden"}, status_code=err_code)

    org_id, ws_id, _rbac_ws, allowed = _resolve_scope(scope_type, scope_id, actor)
    if not allowed:
        return JSONResponse({"error": "forbidden"}, status_code=403)

    raw_policy = body.get("policy") if isinstance(body.get("policy"), dict) else body
    try:
        policy = DLPPolicy.from_dict(raw_policy)
    except Exception as exc:
        return JSONResponse({"error": f"invalid DLP policy: {exc}"}, status_code=400)

    engine = get_dlp_engine()
    await asyncio.to_thread(engine.set_policy, policy, org_id=org_id, workspace_id=ws_id)
    return JSONResponse({
        "scope_type": scope_type,
        "scope_id": ws_id or org_id or "default",
        "policy": policy.to_dict(),
    })


@router.delete("/api/identity/dlp")
async def delete_dlp_policy(
    request: Request,
    scope_type: str = "workspace",
    scope_id: str = "",
):
    req_ws = scope_id.strip() if scope_type == "workspace" and scope_id.strip() else None
    actor, _, err_code = authorize_route_actor(request, "dlp:write", workspace_id=req_ws)
    if err_code:
        return JSONResponse({"error": "unauthorized" if err_code == 401 else "forbidden"}, status_code=err_code)

    org_id, ws_id, _rbac_ws, allowed = _resolve_scope(scope_type, scope_id, actor)
    if not allowed:
        return JSONResponse({"error": "forbidden"}, status_code=403)

    deleted = await asyncio.to_thread(get_dlp_engine().delete_policy, org_id=org_id, workspace_id=ws_id)
    return JSONResponse({
        "deleted": deleted,
        "scope_type": scope_type,
        "scope_id": ws_id or org_id or "default",
    })


@router.post("/api/identity/dlp/inspect")
async def inspect_dlp_text(request: Request):
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "invalid_json"}, status_code=400)
    if not isinstance(body, dict) or not isinstance(body.get("text"), str):
        return JSONResponse({"error": "string 'text' is required"}, status_code=400)

    ws = str(body.get("workspace_id") or "").strip() or None
    actor, _, err_code = authorize_route_actor(request, "dlp:read", workspace_id=ws)
    if err_code:
        return JSONResponse({"error": "unauthorized" if err_code == 401 else "forbidden"}, status_code=err_code)

    if _is_scoped(actor) and ws is not None:
        actor_ws = (actor or {}).get("workspace_id")
        actor_org = (actor or {}).get("org_id")
        if isinstance(actor_ws, str) and actor_ws:
            if actor_ws != ws:
                return JSONResponse({"error": "forbidden"}, status_code=403)
        elif isinstance(actor_org, str) and actor_org:
            if not workspace_belongs_to_org(ws, actor_org):
                return JSONResponse({"error": "forbidden"}, status_code=403)
        else:
            return JSONResponse({"error": "forbidden"}, status_code=403)

    eff_ws = (
        str((actor or {}).get("workspace_id") or ws or "default")
        if _is_scoped(actor)
        else (ws or "default")
    )
    eff_org = (
        str((actor or {}).get("org_id"))
        if isinstance((actor or {}).get("org_id"), str)
        else (str(body.get("org_id") or "").strip() or None)
    )
    decision = await asyncio.to_thread(
        get_dlp_engine().inspect_text,
        body["text"],
        direction=str(body.get("direction") or "dry_run"),
        org_id=eff_org,
        workspace_id=eff_ws,
        record_audit=False,
    )
    return JSONResponse({
        "action": decision.action,
        "matched": decision.matched,
        "findings": list(decision.findings),
        "blocked": decision.blocked,
        "sanitized_text": decision.sanitized_text,
        "reason": decision.reason,
    })


@router.get("/api/identity/dlp/anomalies")
async def list_dlp_anomalies(
    request: Request,
    actor_key: str | None = None,
    limit: int = 100,
):
    actor, _, err_code = authorize_route_actor(request, "dlp:read")
    if err_code:
        return JSONResponse({"error": "unauthorized" if err_code == 401 else "forbidden"}, status_code=err_code)
    target_key = actor_key
    if _is_scoped(actor) and actor is not None:
        ws = actor.get("workspace_id")
        org = actor.get("org_id")
        principal = str(actor.get("principal_id") or "")
        if isinstance(ws, str) and ws:
            allowed_keys = {k for k in (principal, f"workspace:{ws}") if k}
            target_key = actor_key if (actor_key and actor_key in allowed_keys) else (principal or f"workspace:{ws}")
        elif isinstance(org, str) and org:
            if actor_key and actor_key.startswith("workspace:") and workspace_belongs_to_org(actor_key.split(":", 1)[1], org):
                target_key = actor_key
            elif principal:
                target_key = principal
            else:
                return JSONResponse({"error": "forbidden"}, status_code=403)
        else:
            if not principal:
                return JSONResponse({"error": "forbidden"}, status_code=403)
            target_key = principal
    alerts = await asyncio.to_thread(get_anomaly_detector().get_alerts, target_key, limit=limit)
    return JSONResponse({
        "alerts": [
            {
                "actor_key": a.actor_key,
                "kind": a.kind,
                "value": a.value,
                "threshold": a.threshold,
                "window_seconds": a.window_seconds,
                "timestamp": a.timestamp,
                "detail": a.detail,
            }
            for a in alerts
        ]
    })


__all__ = ["router"]
