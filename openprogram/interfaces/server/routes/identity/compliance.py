"""REST endpoints for compliance evidence generation/verification and WORM retention locks."""
from __future__ import annotations

import asyncio
import math
from typing import Any

from fastapi import Request
from fastapi.responses import JSONResponse

from openprogram.interfaces.server.rbac import authorize_route_actor


def _is_scoped(actor: dict[str, Any] | None) -> bool:
    from openprogram.state.authority import SCOPED_SPEAKER_KINDS

    return (
        isinstance(actor, dict)
        and actor.get("speaker_kind") in SCOPED_SPEAKER_KINDS
        and "*" not in (actor.get("scopes") or ())
    )


def _authorize_any(
    request: Request,
    *scopes: str,
    workspace_id: str | None = None,
) -> tuple[dict[str, Any] | None, JSONResponse | None]:
    last_code = 403
    for scope in scopes:
        actor, _session, err_code = authorize_route_actor(request, scope, workspace_id=workspace_id)
        if err_code == 0 and actor is not None:
            return actor, None
        if err_code == 401:
            return None, JSONResponse({"error": "unauthorized"}, status_code=401)
        last_code = err_code
    return None, JSONResponse({"error": "forbidden"}, status_code=last_code)


def register(app) -> None:
    @app.get("/api/compliance/evidence")
    async def get_compliance_evidence(
        request: Request,
        framework: str = "all",
        workspace_id: str | None = None,
    ):
        actor, err = _authorize_any(
            request, "compliance:read", "audit:read", workspace_id=workspace_id
        )
        if err is not None:
            return err
        effective_ws = workspace_id
        if _is_scoped(actor):
            assert actor is not None
            actor_ws = actor.get("workspace_id")
            if isinstance(actor_ws, str) and actor_ws:
                if workspace_id is not None and workspace_id != actor_ws:
                    return JSONResponse({"error": "forbidden"}, status_code=403)
                effective_ws = actor_ws
        from openprogram.operations.compliance import ComplianceEvidenceBuilder

        try:
            bundle = await asyncio.to_thread(
                ComplianceEvidenceBuilder().build_bundle,
                framework=framework,
                workspace_id=effective_ws,
            )
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        return JSONResponse(bundle)

    @app.post("/api/compliance/evidence/verify")
    async def verify_compliance_evidence(request: Request):
        _actor, err = _authorize_any(request, "compliance:read", "audit:read")
        if err is not None:
            return err
        try:
            body = await request.json()
        except Exception:
            return JSONResponse({"error": "invalid_json"}, status_code=400)
        from openprogram.operations.compliance import verify_evidence_bundle

        result = await asyncio.to_thread(verify_evidence_bundle, body)
        return JSONResponse(result)

    @app.get("/api/compliance/retention")
    async def list_retention_locks(request: Request):
        actor, err = _authorize_any(request, "compliance:read", "audit:read")
        if err is not None:
            return err
        from openprogram.state.audit_chain import get_audit_chain_store

        locks = await asyncio.to_thread(get_audit_chain_store().list_retention_locks)
        if _is_scoped(actor):
            assert actor is not None
            actor_ws = actor.get("workspace_id")
            if isinstance(actor_ws, str) and actor_ws:
                locks = [lk for lk in locks if lk["workspace_id"] == actor_ws]
        return JSONResponse({"retention_locks": locks})

    @app.post("/api/compliance/retention")
    async def set_retention_lock(request: Request):
        try:
            body = await request.json()
        except Exception:
            return JSONResponse({"error": "invalid_json"}, status_code=400)
        if not isinstance(body, dict):
            return JSONResponse({"error": "body_must_be_object"}, status_code=400)
        workspace_id = str(body.get("workspace_id") or "").strip()
        retain_until = body.get("retain_until")
        if (
            not workspace_id
            or isinstance(retain_until, bool)
            or not isinstance(retain_until, (int, float))
            or not math.isfinite(float(retain_until))
        ):
            return JSONResponse(
                {"error": "workspace_id and finite numeric retain_until are required"},
                status_code=400,
            )
        actor, err = _authorize_any(
            request, "compliance:manage", "orgs:*", workspace_id=workspace_id
        )
        if err is not None:
            return err
        from openprogram.state.audit_chain import get_audit_chain_store

        actor_id = str((actor or {}).get("principal_id") or "owner")
        try:
            lock = await asyncio.to_thread(
                get_audit_chain_store().set_retention_lock,
                workspace_id,
                retain_until=float(retain_until),
                legal_hold=bool(body.get("legal_hold", False)),
                reason=str(body.get("reason") or ""),
                set_by=actor_id,
            )
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=409)
        return JSONResponse({"retention_lock": lock})

    @app.post("/api/compliance/retention/{workspace_id}/release-hold")
    async def release_legal_hold(workspace_id: str, request: Request):
        actor, err = _authorize_any(
            request, "compliance:manage", "orgs:*", workspace_id=workspace_id
        )
        if err is not None:
            return err
        try:
            body = await request.json()
        except Exception:
            body = {}
        reason = str(body.get("reason") or "") if isinstance(body, dict) else ""
        from openprogram.state.audit_chain import get_audit_chain_store

        actor_id = str((actor or {}).get("principal_id") or "owner")
        lock = await asyncio.to_thread(
            get_audit_chain_store().release_legal_hold,
            workspace_id,
            set_by=actor_id,
            reason=reason,
        )
        if lock is None:
            return JSONResponse({"error": "retention_lock_not_found"}, status_code=404)
        return JSONResponse({"retention_lock": lock})


__all__ = ["register"]
