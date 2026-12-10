"""Scoped API key management routes (``/api/auth/keys``)."""
from __future__ import annotations

import asyncio
import json
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from openprogram.interfaces.server.rbac import authorize_route_actor, get_api_key_store


class APIKeyCreateRequest(BaseModel):
    name: str
    workspace_id: str = "default"
    org_id: str | None = None
    role: str = "member"
    scopes: list[str] = Field(default_factory=list)
    ttl_seconds: float | None = None


class APIKeyRotateRequest(BaseModel):
    grace_seconds: float = 3600.0
    ttl_seconds: float | None = None
    name: str | None = None


def _openapi_body(model_cls: type[BaseModel]) -> dict[str, Any]:
    return {
        "requestBody": {
            "required": True,
            "content": {"application/json": {"schema": model_cls.model_json_schema()}},
        }
    }


def register(app) -> None:
    """Register ``/api/auth/keys`` routes on the FastAPI app."""
    router = APIRouter()

    @router.post("/api/auth/keys", openapi_extra=_openapi_body(APIKeyCreateRequest))
    async def api_create_api_key(request: Request):
        try:
            raw = await request.body()
            body = json.loads(raw) if raw and raw.strip() else {}
            if not isinstance(body, dict):
                raise ValueError("body must be a JSON object")
            target_ws = str(body.get("workspace_id") or "default").strip() or "default"
            ttl = body.get("ttl_seconds")
            if ttl is not None and (isinstance(ttl, bool) or not isinstance(ttl, (int, float)) or ttl <= 0):
                raise ValueError("ttl_seconds must be a positive number")
            scopes = body.get("scopes")
            if scopes is not None and not isinstance(scopes, list):
                raise ValueError("scopes must be a list of strings")
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

        actor, _, err_code = authorize_route_actor(request, "keys:manage", workspace_id=target_ws)
        if err_code:
            return JSONResponse({"error": "unauthorized" if err_code == 401 else "forbidden"}, status_code=err_code)

        req_role = str(body.get("role") or "member").strip().lower()
        req_principal = body.get("principal_id")
        from openprogram.state.authority import SCOPED_SPEAKER_KINDS

        if isinstance(actor, dict) and (
            actor.get("speaker_kind") in SCOPED_SPEAKER_KINDS
            or "*" not in (actor.get("scopes") or ())
        ):
            from openprogram.state.authority import ROLE_DEFAULT_SCOPES, authority_has_scope

            if req_role == "owner":
                return JSONResponse({"error": "forbidden: cannot mint owner key from api_key"}, status_code=403)
            if req_principal is not None and str(req_principal) != str(actor.get("principal_id") or ""):
                return JSONResponse({"error": "forbidden: cannot override principal_id"}, status_code=403)
            effective_req_scopes = (
                [str(s).strip() for s in scopes if isinstance(s, str) and s.strip()]
                if scopes is not None and len(scopes) > 0
                else sorted(ROLE_DEFAULT_SCOPES.get(req_role, ()))
            )
            if any(sc == "*" or not authority_has_scope(actor, sc) for sc in effective_req_scopes):
                return JSONResponse({"error": "forbidden: requested scopes exceed caller grant"}, status_code=403)

        def _issue():
            return get_api_key_store().issue_key(
                str(body.get("name") or ""),
                principal_id=req_principal or (actor.get("principal_id") if actor else None),
                workspace_id=target_ws,
                org_id=body.get("org_id"),
                role=req_role,
                scopes=scopes,
                ttl_seconds=ttl,
            )

        try:
            plaintext, record = await asyncio.to_thread(_issue)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        from openprogram.state.audit_chain import get_audit_chain_store

        await asyncio.to_thread(
            get_audit_chain_store().append,
            category="auth",
            action="api_key.issued",
            outcome="success",
            actor_principal=actor.get("principal_id") if actor else None,
            workspace_id=target_ws,
            resource=record.key_id,
            metadata={"role": record.role, "prefix": record.prefix},
        )
        return JSONResponse({"ok": True, "key": plaintext, "record": record.public_dict()}, status_code=201)

    @router.get("/api/auth/keys")
    async def api_list_api_keys(request: Request, workspace_id: str | None = None):
        actor, _, err_code = authorize_route_actor(request, "keys:manage", workspace_id=workspace_id)
        if err_code:
            return JSONResponse({"error": "unauthorized" if err_code == 401 else "forbidden"}, status_code=err_code)
        actor_ws = actor.get("workspace_id") if isinstance(actor, dict) else None
        effective_ws = workspace_id or (str(actor_ws) if isinstance(actor_ws, str) and actor_ws else None)
        records = await asyncio.to_thread(get_api_key_store().list_keys, workspace_id=effective_ws)
        return JSONResponse({"keys": [r.public_dict() for r in records]})

    @router.delete("/api/auth/keys/{key_id}")
    async def api_revoke_api_key(key_id: str, request: Request):
        actor, _, err_code = authorize_route_actor(request, "keys:manage")
        if err_code:
            return JSONResponse({"error": "unauthorized" if err_code == 401 else "forbidden"}, status_code=err_code)
        store = get_api_key_store()
        actor_ws = actor.get("workspace_id") if isinstance(actor, dict) else None
        if isinstance(actor_ws, str) and actor_ws:
            existing = await asyncio.to_thread(store.list_keys)
            target = next((k for k in existing if k.key_id == key_id), None)
            if target is not None and target.workspace_id != actor_ws:
                return JSONResponse({"error": "forbidden"}, status_code=403)
        revoked = await asyncio.to_thread(store.revoke_key, key_id)
        if not revoked:
            return JSONResponse({"error": "not_found", "key_id": key_id}, status_code=404)
        from openprogram.state.audit_chain import get_audit_chain_store

        await asyncio.to_thread(
            get_audit_chain_store().append,
            category="auth",
            action="api_key.revoked",
            outcome="success",
            actor_principal=actor.get("principal_id") if actor else None,
            workspace_id=str(actor_ws) if isinstance(actor_ws, str) and actor_ws else None,
            resource=key_id,
        )
        return JSONResponse({"ok": True, "key_id": key_id, "revoked": True})

    @router.post("/api/auth/keys/{key_id}/rotate", openapi_extra=_openapi_body(APIKeyRotateRequest))
    async def api_rotate_api_key(key_id: str, request: Request):
        try:
            raw = await request.body()
            if len(raw) > 64 * 1024:
                return JSONResponse({"error": "request_body_too_large"}, status_code=413)
            body = json.loads(raw) if raw and raw.strip() else {}
            if not isinstance(body, dict):
                raise ValueError("body must be a JSON object")
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

        actor, _, err_code = authorize_route_actor(request, "keys:manage")
        if err_code:
            return JSONResponse({"error": "unauthorized" if err_code == 401 else "forbidden"}, status_code=err_code)

        store = get_api_key_store()
        target = await asyncio.to_thread(store.get_key, key_id)
        if target is None:
            return JSONResponse({"error": "not_found", "key_id": key_id}, status_code=404)

        actor2, _, err_code2 = authorize_route_actor(
            request, "keys:manage", workspace_id=target.workspace_id
        )
        if err_code2:
            return JSONResponse({"error": "unauthorized" if err_code2 == 401 else "forbidden"}, status_code=err_code2)
        actor = actor2

        from openprogram.state.authority import SCOPED_SPEAKER_KINDS, authority_has_scope
        from openprogram.state.org_hierarchy import workspace_belongs_to_org

        is_scoped = isinstance(actor, dict) and (
            actor.get("speaker_kind") in SCOPED_SPEAKER_KINDS
            or "*" not in (actor.get("scopes") or ())
        )
        if is_scoped and isinstance(actor, dict):
            actor_ws = actor.get("workspace_id")
            actor_org = actor.get("org_id")
            if isinstance(actor_ws, str) and actor_ws:
                if target.workspace_id != actor_ws:
                    return JSONResponse({"error": "forbidden"}, status_code=403)
            elif isinstance(actor_org, str) and actor_org:
                if not workspace_belongs_to_org(target.workspace_id, actor_org):
                    return JSONResponse({"error": "forbidden"}, status_code=403)
            else:
                return JSONResponse({"error": "forbidden"}, status_code=403)
            if target.role == "owner":
                return JSONResponse({"error": "forbidden: cannot rotate owner key"}, status_code=403)
            same_principal = bool(actor.get("principal_id")) and target.principal_id == actor.get("principal_id")
            caller_role = str(actor.get("role") or "member").lower()
            if not same_principal and not (caller_role == "admin" and target.role not in {"owner", "admin"}):
                return JSONResponse({"error": "forbidden: cannot rotate another principal's key"}, status_code=403)
            if any(sc == "*" or not authority_has_scope(actor, sc) for sc in target.scopes):
                return JSONResponse({"error": "forbidden: target key scopes exceed caller grant"}, status_code=403)

        grace_val = body.get("grace_seconds", 3600.0)
        ttl_val = body.get("ttl_seconds")
        new_name = body.get("name")

        try:
            rotated = await asyncio.to_thread(
                lambda: store.rotate_key(
                    key_id,
                    grace_seconds=grace_val,
                    ttl_seconds=ttl_val,
                    name=new_name,
                )
            )
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        if rotated is None:
            return JSONResponse({"error": "not_found", "key_id": key_id}, status_code=404)

        plaintext, new_rec, old_rec = rotated
        from openprogram.state.audit_chain import get_audit_chain_store

        await asyncio.to_thread(
            get_audit_chain_store().append,
            category="auth",
            action="api_key.rotated",
            outcome="success",
            actor_principal=actor.get("principal_id") if actor else None,
            workspace_id=new_rec.workspace_id,
            resource=new_rec.key_id,
            metadata={
                "old_key_id": old_rec.key_id,
                "new_key_id": new_rec.key_id,
                "grace_seconds": grace_val,
                "old_expires_at": old_rec.expires_at,
                "old_revoked_at": old_rec.revoked_at,
            },
        )
        return JSONResponse(
            {
                "ok": True,
                "key": plaintext,
                "record": new_rec.public_dict(),
                "previous_record": old_rec.public_dict(),
            },
            status_code=201,
        )

    app.include_router(router)


__all__ = ["register"]
