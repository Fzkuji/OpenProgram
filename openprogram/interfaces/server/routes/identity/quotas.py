"""Dynamic tenant quota & rate-limit management endpoints (``/api/identity/quotas``)."""
from __future__ import annotations

import asyncio
import json
import logging
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from openprogram.interfaces.server.rbac import authorize_route_actor

_log = logging.getLogger(__name__)
_MAX_QUOTA_BODY_BYTES = 128 * 1024


class TenantQuotaUpdateRequest(BaseModel):
    org_id: str | None = None
    rpm: int = 120
    burst: int = 30
    max_concurrent: int = 16
    tpm: int = 0
    spend_cap_usd: float | None = None
    soft_budget_ratio: float = 0.80
    window_seconds: float = 3600.0


def _openapi_body(model_cls: type[BaseModel]) -> dict[str, Any]:
    return {
        "requestBody": {
            "required": True,
            "content": {"application/json": {"schema": model_cls.model_json_schema()}},
        }
    }


def _authorize_any(request: Request, *scopes: str) -> tuple[dict[str, Any] | None, int]:
    last_err = 403
    for sc in scopes:
        actor, _session, err_code = authorize_route_actor(request, sc)
        if err_code == 401:
            return None, 401
        if err_code == 0 and actor is not None:
            return actor, 0
        last_err = err_code or 403
    return None, last_err


def _is_scoped_actor(actor: dict[str, Any] | None) -> bool:
    from openprogram.state.authority import SCOPED_SPEAKER_KINDS

    if not isinstance(actor, dict):
        return False
    return actor.get("speaker_kind") in SCOPED_SPEAKER_KINDS or "*" not in (actor.get("scopes") or ())


def _can_access_tenant(actor: dict[str, Any], tenant_id: str) -> bool:
    if not _is_scoped_actor(actor):
        return True
    actor_ws = actor.get("workspace_id")
    actor_org = actor.get("org_id")
    if isinstance(actor_ws, str) and actor_ws:
        return tenant_id == actor_ws
    if isinstance(actor_org, str) and actor_org:
        from openprogram.state.org_hierarchy import workspace_belongs_to_org

        return tenant_id == actor_org or workspace_belongs_to_org(tenant_id, actor_org)
    return False


def _resolved_actor_org(actor: dict[str, Any], requested_org: Any, tenant_id: str) -> tuple[str | None, JSONResponse | None]:
    req_org = str(requested_org).strip() if isinstance(requested_org, str) and requested_org.strip() else None
    if not _is_scoped_actor(actor):
        if req_org is not None:
            return req_org, None
        from openprogram.state.org_hierarchy import get_org_hierarchy_store

        try:
            ws = get_org_hierarchy_store().get_workspace(tenant_id)
            if ws is not None and ws.org_id:
                return ws.org_id, None
        except Exception:
            _log.debug("org lookup skipped for tenant quota", exc_info=True)
        return None, None
    actor_org = actor.get("org_id") if isinstance(actor.get("org_id"), str) and actor.get("org_id") else None
    if actor_org is not None:
        if req_org is not None and req_org != actor_org:
            return None, JSONResponse({"error": "forbidden"}, status_code=403)
        return actor_org, None
    from openprogram.state.org_hierarchy import get_org_hierarchy_store

    try:
        ws = get_org_hierarchy_store().get_workspace(tenant_id)
        ws_org = ws.org_id if ws is not None and ws.org_id else None
        if req_org is not None and req_org != ws_org:
            return None, JSONResponse({"error": "forbidden"}, status_code=403)
        return ws_org, None
    except Exception:
        return None, JSONResponse({"error": "forbidden"}, status_code=403)


def register(app) -> None:
    """Register dynamic tenant quota management routes."""
    router = APIRouter()

    @router.get("/api/identity/quotas")
    async def api_list_quotas(request: Request, org_id: str | None = None, tenant_id: str | None = None):
        actor, err_code = _authorize_any(request, "quotas:manage", "analytics:read")
        if err_code or actor is None:
            return JSONResponse({"error": "unauthorized" if err_code == 401 else "forbidden"}, status_code=err_code or 401)
        from openprogram.state.tenant_quotas import get_tenant_quota_store

        if _is_scoped_actor(actor):
            actor_ws = actor.get("workspace_id")
            actor_org = actor.get("org_id")
            if isinstance(actor_ws, str) and actor_ws:
                if tenant_id and tenant_id != actor_ws:
                    return JSONResponse({"error": "forbidden"}, status_code=403)
                rows = await asyncio.to_thread(get_tenant_quota_store().list_quotas, tenant_id=actor_ws)
                return JSONResponse({"quotas": rows})
            if isinstance(actor_org, str) and actor_org:
                if org_id and org_id != actor_org:
                    return JSONResponse({"error": "forbidden"}, status_code=403)
                all_rows = await asyncio.to_thread(get_tenant_quota_store().list_quotas, tenant_id=tenant_id)
                from openprogram.state.org_hierarchy import workspace_belongs_to_org

                filtered = [
                    r for r in all_rows
                    if r.get("tenant_id") == actor_org
                    or r.get("org_id") == actor_org
                    or workspace_belongs_to_org(r.get("tenant_id"), actor_org)
                ]
                return JSONResponse({"quotas": filtered})
            return JSONResponse({"error": "forbidden"}, status_code=403)

        rows = await asyncio.to_thread(get_tenant_quota_store().list_quotas, tenant_id=tenant_id, org_id=org_id)
        return JSONResponse({"quotas": rows})

    @router.get("/api/identity/quotas/{tenant_id}")
    async def api_get_quota(tenant_id: str, request: Request):
        actor, err_code = _authorize_any(request, "quotas:manage", "analytics:read")
        if err_code or actor is None:
            return JSONResponse({"error": "unauthorized" if err_code == 401 else "forbidden"}, status_code=err_code or 401)
        allowed = await asyncio.to_thread(_can_access_tenant, actor, tenant_id)
        if not allowed:
            return JSONResponse({"error": "forbidden"}, status_code=403)

        def _fetch():
            from openprogram.interfaces.server.rate_limit import get_default_rate_limiter
            from openprogram.models.providers.streaming.budget import get_spend_circuit_breaker
            from openprogram.state.authority import is_scoped_principal
            from openprogram.state.tenant_quotas import get_tenant_quota_store

            rec = get_tenant_quota_store().get_quota(tenant_id)
            limiter_snap = get_default_rate_limiter().snapshot(tenant_id)
            spend_snap = get_spend_circuit_breaker().snapshot(tenant_id=tenant_id)
            if isinstance(spend_snap, dict) and is_scoped_principal(actor):
                spend_snap = {
                    k: v
                    for k, v in spend_snap.items()
                    if k not in {"global_spend_usd", "global_cap_usd"}
                }
            return {
                "tenant_id": tenant_id,
                "quota": rec.to_dict() if rec is not None else None,
                "rate_limit": limiter_snap,
                "spend": spend_snap,
            }

        return JSONResponse(await asyncio.to_thread(_fetch))

    @router.put("/api/identity/quotas/{tenant_id}", openapi_extra=_openapi_body(TenantQuotaUpdateRequest))
    async def api_upsert_quota(tenant_id: str, request: Request):
        actor, err_code = _authorize_any(request, "quotas:manage", "orgs:manage")
        if err_code or actor is None:
            return JSONResponse({"error": "unauthorized" if err_code == 401 else "forbidden"}, status_code=err_code or 401)
        allowed = await asyncio.to_thread(_can_access_tenant, actor, tenant_id)
        if not allowed:
            return JSONResponse({"error": "forbidden"}, status_code=403)
        raw = await request.body()
        if len(raw) > _MAX_QUOTA_BODY_BYTES:
            return JSONResponse({"error": "request body too large"}, status_code=413)
        try:
            body = json.loads(raw) if raw and raw.strip() else {}
        except ValueError as exc:
            return JSONResponse({"error": f"invalid JSON: {exc}"}, status_code=400)
        if not isinstance(body, dict):
            return JSONResponse({"error": "body must be a JSON object"}, status_code=400)

        eff_org, org_err = await asyncio.to_thread(_resolved_actor_org, actor, body.get("org_id"), tenant_id)
        if org_err is not None:
            return org_err

        def _apply():
            from openprogram.interfaces.server.rate_limit import get_default_rate_limiter
            from openprogram.state.audit_chain import get_audit_chain_store
            from openprogram.state.tenant_quotas import get_tenant_quota_store

            store = get_tenant_quota_store()
            rec = store.upsert_quota(
                tenant_id,
                org_id=eff_org,
                rpm=body.get("rpm", 120),
                burst=body.get("burst", 30),
                max_concurrent=body.get("max_concurrent", 16),
                tpm=body.get("tpm", 0),
                spend_cap_usd=body.get("spend_cap_usd"),
                soft_budget_ratio=body.get("soft_budget_ratio", 0.80),
                window_seconds=body.get("window_seconds", 3600.0),
                updated_by=actor.get("principal_id") if isinstance(actor, dict) else None,
            )
            get_default_rate_limiter().sync_from_quota_store(force=True)
            get_audit_chain_store().append(
                category="quota",
                action="quota.updated",
                outcome="success",
                actor_principal=actor.get("principal_id") if isinstance(actor, dict) else None,
                workspace_id=tenant_id,
                resource=tenant_id,
                metadata={
                    "rpm": rec.rpm,
                    "burst": rec.burst,
                    "max_concurrent": rec.max_concurrent,
                    "tpm": rec.tpm,
                    "spend_cap_usd": rec.spend_cap_usd,
                },
            )
            return rec.to_dict()

        try:
            saved = await asyncio.to_thread(_apply)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        return JSONResponse({"ok": True, "quota": saved})

    @router.delete("/api/identity/quotas/{tenant_id}")
    async def api_delete_quota(tenant_id: str, request: Request):
        actor, err_code = _authorize_any(request, "quotas:manage", "orgs:manage")
        if err_code or actor is None:
            return JSONResponse({"error": "unauthorized" if err_code == 401 else "forbidden"}, status_code=err_code or 401)
        allowed = await asyncio.to_thread(_can_access_tenant, actor, tenant_id)
        if not allowed:
            return JSONResponse({"error": "forbidden"}, status_code=403)

        def _remove() -> bool:
            from openprogram.interfaces.server.rate_limit import get_default_rate_limiter
            from openprogram.state.audit_chain import get_audit_chain_store
            from openprogram.state.tenant_quotas import get_tenant_quota_store

            deleted = get_tenant_quota_store().delete_quota(tenant_id)
            if not deleted:
                return False
            get_default_rate_limiter().delete_policy(tenant_id)
            get_audit_chain_store().append(
                category="quota",
                action="quota.deleted",
                outcome="success",
                actor_principal=actor.get("principal_id") if isinstance(actor, dict) else None,
                workspace_id=tenant_id,
                resource=tenant_id,
            )
            return True

        if not await asyncio.to_thread(_remove):
            return JSONResponse({"error": "not_found", "tenant_id": tenant_id}, status_code=404)
        return JSONResponse({"ok": True, "tenant_id": tenant_id, "deleted": True})

    app.include_router(router)


__all__ = ["register"]
