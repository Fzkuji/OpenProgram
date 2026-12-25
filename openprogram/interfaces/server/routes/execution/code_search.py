"""REST routes for native semantic code search and subagent budget envelope introspection."""
from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from openprogram.interfaces.server.rbac import caller_tenant
from openprogram.interfaces.server.routes.execution.sandboxes import (
    _authorize_any,
    _json_body,
)


def _run_semantic_search_sync(
    *,
    query: str,
    root: str | None,
    kind: str | None,
    limit: int,
    focus_paths: list[str],
    unrestricted: bool,
) -> list[dict[str, Any]]:
    from openprogram.programs.tools.code.repo_graph import _resolve_allowed_root
    from openprogram.state.code_index import get_pooled_repo_index

    boundary = _resolve_allowed_root()
    if boundary is not None:
        base = Path(boundary).resolve()
        target = Path(root).resolve() if root else base
        if not target.is_relative_to(base):
            raise PermissionError(f"root {str(target)!r} escapes allowed workspace {str(base)!r}")
    else:
        if not unrestricted:
            raise PermissionError(
                "semantic code search outside an active session requires unrestricted owner scope"
            )
        target = Path(root).resolve() if root is not None else Path.cwd().resolve()

    if not target.is_dir():
        raise ValueError(f"repository directory does not exist: {str(target)!r}")

    idx = get_pooled_repo_index(target, refresh=True, min_interval_s=2.0)
    return idx.semantic_search(
        query,
        limit=limit,
        focus_paths=focus_paths,
        kind=kind,
    )


def register(app: Any) -> None:
    """Register semantic code search and execution envelope routes on *app*."""
    router = APIRouter()

    @router.post("/api/code/semantic-search")
    async def semantic_code_search_route(request: Request):
        actor, err = _authorize_any(request, "executions:read", "read:*", "sandboxes:read")
        if err is not None:
            return err
        _ws, _org, unrestricted, _principal = caller_tenant(actor)
        try:
            body = await _json_body(request)
        except Exception:
            return JSONResponse({"error": "invalid_json"}, status_code=400)
        query = str(body.get("query") or "").strip()
        if not query:
            return JSONResponse({"error": "query is required"}, status_code=400)
        raw_root = body.get("root")
        root = str(raw_root).strip() if isinstance(raw_root, str) and raw_root.strip() else None
        raw_kind = body.get("kind")
        kind = str(raw_kind).strip() if isinstance(raw_kind, str) and raw_kind.strip() else None
        try:
            limit = max(1, min(int(body.get("limit", 20)), 200))
        except (TypeError, ValueError):
            return JSONResponse({"error": "limit must be an integer"}, status_code=400)
        raw_focus = body.get("focus_paths")
        focus_paths = (
            [str(p).strip() for p in raw_focus if str(p).strip()]
            if isinstance(raw_focus, list)
            else []
        )
        try:
            results = await asyncio.to_thread(
                _run_semantic_search_sync,
                query=query,
                root=root,
                kind=kind,
                limit=limit,
                focus_paths=focus_paths,
                unrestricted=unrestricted,
            )
            return JSONResponse({"query": query, "count": len(results), "results": results})
        except PermissionError as exc:
            return JSONResponse({"error": str(exc)}, status_code=403)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

    @router.get("/api/executions/{execution_id}/envelope")
    async def get_execution_envelope_route(execution_id: str, request: Request):
        actor, err = _authorize_any(request, "executions:read", "read:*")
        if err is not None:
            return err
        ws, _org, unrestricted, _principal = caller_tenant(actor)

        def _fetch() -> tuple[dict[str, Any] | None, bool]:
            from openprogram.runtime.jobs.subagent_envelope import get_envelope_tracker

            tracker = get_envelope_tracker(execution_id)
            if tracker is None:
                return None, True
            if not unrestricted and tracker.workspace_id != ws:
                return None, False
            return tracker.snapshot(), True

        snap, allowed = await asyncio.to_thread(_fetch)
        if not allowed:
            return JSONResponse({"error": "forbidden"}, status_code=403)
        if snap is None:
            return JSONResponse({"error": "envelope_not_found"}, status_code=404)
        return JSONResponse({"execution_id": execution_id, "envelope": snap})

    app.include_router(router)
