"""Tamper-evident audit chain query, verification, and export routes (``/api/audit/*``)."""
from __future__ import annotations

import asyncio
from dataclasses import asdict

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response

from openprogram.interfaces.server.rbac import authorize_route_actor
from openprogram.state.audit_chain import get_audit_chain_store


def register(app) -> None:
    """Register ``/api/audit/*`` endpoints on the FastAPI app."""
    router = APIRouter()

    @router.get("/api/audit/events")
    async def api_list_audit_events(
        request: Request,
        category: str | None = None,
        workspace_id: str | None = None,
        since: float | None = None,
        until: float | None = None,
        limit: int = 200,
    ):
        actor, _, err_code = authorize_route_actor(request, "audit:read", workspace_id=workspace_id)
        if err_code:
            return JSONResponse({"error": "unauthorized" if err_code == 401 else "forbidden"}, status_code=err_code)
        actor_ws = actor.get("workspace_id") if isinstance(actor, dict) else None
        effective_ws = workspace_id or (str(actor_ws) if isinstance(actor_ws, str) and actor_ws else None)
        entries = await asyncio.to_thread(
            get_audit_chain_store().query,
            category=category,
            workspace_id=effective_ws,
            since=since,
            until=until,
            limit=max(1, min(int(limit), 2000)),
        )
        return JSONResponse({"events": [asdict(e) for e in entries]})

    @router.get("/api/audit/verify")
    async def api_verify_audit_chain(request: Request):
        actor, _, err_code = authorize_route_actor(request, "audit:read")
        if err_code:
            return JSONResponse({"error": "unauthorized" if err_code == 401 else "forbidden"}, status_code=err_code)
        from openprogram.state.authority import SCOPED_SPEAKER_KINDS

        if isinstance(actor, dict) and actor.get("speaker_kind") in SCOPED_SPEAKER_KINDS:
            actor_ws = actor.get("workspace_id")
            if isinstance(actor_ws, str) and actor_ws and "*" not in (actor.get("scopes") or ()):
                return JSONResponse({"error": "forbidden"}, status_code=403)
        verdict = await asyncio.to_thread(get_audit_chain_store().verify_chain)
        return JSONResponse(asdict(verdict), status_code=200 if verdict.valid else 409)

    @router.get("/api/audit/export")
    async def api_export_audit_chain(
        request: Request,
        format: str = "jsonl",  # noqa: A002 - public query parameter
        category: str | None = None,
        workspace_id: str | None = None,
        since: float | None = None,
        until: float | None = None,
        limit: int = 5000,
    ):
        actor, _, err_code = authorize_route_actor(request, "audit:export", workspace_id=workspace_id)
        if err_code:
            return JSONResponse({"error": "unauthorized" if err_code == 401 else "forbidden"}, status_code=err_code)
        fmt = str(format or "jsonl").strip().lower()
        if fmt not in {"jsonl", "csv"}:
            return JSONResponse({"error": "format must be jsonl or csv"}, status_code=400)
        actor_ws = actor.get("workspace_id") if isinstance(actor, dict) else None
        effective_ws = workspace_id or (str(actor_ws) if isinstance(actor_ws, str) and actor_ws else None)
        store = get_audit_chain_store()
        kwargs = {
            "category": category,
            "workspace_id": effective_ws,
            "since": since,
            "until": until,
            "limit": max(1, min(int(limit), 10_000)),
        }
        if fmt == "csv":
            body = await asyncio.to_thread(store.export_csv, **kwargs)
            return Response(
                content=body,
                media_type="text/csv; charset=utf-8",
                headers={"Content-Disposition": 'attachment; filename="audit_events.csv"'},
            )
        body = await asyncio.to_thread(store.export_jsonl, **kwargs)
        return Response(
            content=body,
            media_type="application/x-ndjson; charset=utf-8",
            headers={"Content-Disposition": 'attachment; filename="audit_events.jsonl"'},
        )

    app.include_router(router)


__all__ = ["register"]
