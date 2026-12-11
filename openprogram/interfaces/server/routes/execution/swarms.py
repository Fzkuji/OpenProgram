"""Distributed swarm orchestration REST endpoints (/api/swarms)."""
from __future__ import annotations

import asyncio
from dataclasses import asdict
import json
import os
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, Field

from openprogram.runtime.conversation.peer_agents.swarm_orchestrator import (
    SwarmTaskSpec,
    get_swarm_orchestrator,
)
from openprogram.state.live_events import (
    SSEConnectionLimitError,
    get_live_event_bus,
    parse_last_event_id,
    swarm_channel,
)


def _caller_workspace(actor: dict[str, Any] | None) -> tuple[str, bool]:
    """Return ``(workspace_id, is_unrestricted)`` from the authenticated caller authority."""
    from openprogram.state.authority import SCOPED_SPEAKER_KINDS

    if not isinstance(actor, dict) or not actor:
        return "default", True
    if actor.get("authority_tier") == "owner" and actor.get("speaker_kind") not in SCOPED_SPEAKER_KINDS:
        ws = actor.get("workspace_id")
        return (str(ws).strip() if isinstance(ws, str) and ws.strip() else "default"), True
    scopes = set(actor.get("scopes") or ())
    if "*" in scopes:
        ws = actor.get("workspace_id")
        return (str(ws).strip() if isinstance(ws, str) and ws.strip() else "default"), True
    ws = actor.get("workspace_id")
    return (str(ws).strip() if isinstance(ws, str) and ws.strip() else "default"), False


def _check_source_repo_allowed(raw_path: str, *, unrestricted: bool) -> JSONResponse | None:
    if "\x00" in raw_path or ".." in Path(raw_path).parts:
        return JSONResponse({"error": "invalid source_repo path"}, status_code=400)
    allowed_root_env = os.environ.get("OPENPROGRAM_WORKSPACE_ROOT", "").strip()
    if allowed_root_env and not unrestricted:
        resolved_repo = Path(raw_path).resolve()
        allowed_root = Path(allowed_root_env).resolve()
        if not resolved_repo.is_relative_to(allowed_root):
            return JSONResponse({"error": "source_repo escapes workspace root"}, status_code=403)
    return None


def _auth_err(code: int) -> JSONResponse:
    return JSONResponse({"error": "unauthorized" if code == 401 else "forbidden"}, status_code=code)


async def _json_body(request: Request) -> dict[str, Any]:
    raw = await request.body()
    if not raw or not raw.strip():
        return {}
    obj = json.loads(raw)
    if not isinstance(obj, dict):
        raise ValueError("body must be a JSON object")
    return obj


class SwarmTaskInput(BaseModel):
    task_id: str = Field(..., min_length=1)
    title: str = Field(..., min_length=1)
    prompt: str = Field(..., min_length=1)
    role: str = "worker"
    required_skills: list[str] = Field(default_factory=list)
    depends_on: list[str] = Field(default_factory=list)
    priority: int = 0
    worktree_branch: str | None = None
    max_budget_usd: float | None = None
    placement: dict[str, Any] | None = None
    write_paths: list[str] = Field(default_factory=list)


class SwarmCreateRequest(BaseModel):
    project_id: str = "default"
    session_id: str | None = None
    tasks: list[SwarmTaskInput] = Field(..., min_length=1)
    max_concurrency: int = Field(default=4, ge=1, le=64)
    total_budget_usd: float | None = Field(default=None, ge=0.0)
    auto_merge: bool = False
    source_repo: str | None = None
    base_ref: str = "HEAD"
    integration_branch: str | None = None


def _openapi_body(model_cls: type[BaseModel]) -> dict[str, Any]:
    return {
        "requestBody": {
            "required": True,
            "content": {"application/json": {"schema": model_cls.model_json_schema()}},
        }
    }


def register(app) -> None:
    """Register distributed swarm CRUD and cancellation endpoints."""
    router = APIRouter()

    @router.post("/api/swarms", openapi_extra=_openapi_body(SwarmCreateRequest))
    async def api_create_swarm(request: Request):
        from openprogram.interfaces.server.rbac import authorize_route_actor

        actor, bound_session, err_code = authorize_route_actor(request, "chat:write")
        if err_code:
            return _auth_err(err_code)
        try:
            body = await _json_body(request)
            req = SwarmCreateRequest.model_validate(body)
        except Exception as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

        ws_id, is_unrestricted = _caller_workspace(actor)
        org_id = actor.get("org_id") if isinstance(actor, dict) and isinstance(actor.get("org_id"), str) else None
        if bound_session and req.session_id and req.session_id != bound_session:
            return JSONResponse({"error": "forbidden"}, status_code=403)
        if req.source_repo:
            repo_err = await asyncio.to_thread(_check_source_repo_allowed, req.source_repo, unrestricted=is_unrestricted)
            if repo_err is not None:
                return repo_err
        from openprogram.state.abac_policy import get_abac_policy_engine

        abac = get_abac_policy_engine()
        try:
            if abac.has_active_policies():
                dec = await asyncio.to_thread(
                    abac.evaluate,
                    actor=actor if isinstance(actor, dict) else {"workspace_id": ws_id, "org_id": org_id},
                    action="swarm:create",
                    resource={
                        "project_id": req.project_id,
                        "task_count": len(req.tasks),
                        "max_concurrency": req.max_concurrency,
                        "total_budget_usd": req.total_budget_usd,
                    },
                    workspace_id=ws_id,
                    org_id=org_id,
                )
                if dec.effect in {"deny", "require_approval"}:
                    return JSONResponse(
                        {
                            "error": "abac_policy_denied",
                            "effect": dec.effect,
                            "policy_id": dec.matched_rule_id,
                            "reason": dec.reason,
                        },
                        status_code=403,
                    )
        except Exception:
            return JSONResponse({"error": "abac_policy_unavailable"}, status_code=503)
        eff_session = bound_session or req.session_id
        specs = [
            SwarmTaskSpec(
                task_id=t.task_id,
                title=t.title,
                prompt=t.prompt,
                role=t.role,
                required_skills=tuple(t.required_skills),
                depends_on=tuple(t.depends_on),
                priority=t.priority,
                worktree_branch=t.worktree_branch,
                max_budget_usd=t.max_budget_usd,
                placement=t.placement,
                write_paths=tuple(t.write_paths),
            )
            for t in req.tasks
        ]
        try:
            rec = await asyncio.to_thread(
                get_swarm_orchestrator().create_swarm,
                project_id=req.project_id,
                workspace_id=ws_id,
                org_id=org_id,
                session_id=eff_session,
                tasks=specs,
                max_concurrency=req.max_concurrency,
                total_budget_usd=req.total_budget_usd,
                auto_merge=req.auto_merge,
                source_repo=req.source_repo,
                base_ref=req.base_ref,
                integration_branch=req.integration_branch,
                authority=actor if isinstance(actor, dict) else None,
            )
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        return JSONResponse({"swarm": asdict(rec)}, status_code=201)

    @router.get("/api/swarms")
    async def api_list_swarms(request: Request, workspace_id: str | None = None):
        from openprogram.interfaces.server.rbac import authorize_route_actor

        actor, _, err_code = authorize_route_actor(request, "read:*")
        if err_code:
            return _auth_err(err_code)
        caller_ws, is_unrestricted = _caller_workspace(actor)
        filter_ws = workspace_id if (is_unrestricted and workspace_id) else (None if is_unrestricted else caller_ws)
        swarms = await asyncio.to_thread(get_swarm_orchestrator().list_swarms, workspace_id=filter_ws)
        return JSONResponse({"swarms": [asdict(s) for s in swarms]})

    @router.get("/api/swarms/{swarm_id}")
    async def api_get_swarm(swarm_id: str, request: Request):
        from openprogram.interfaces.server.rbac import authorize_route_actor

        actor, _, err_code = authorize_route_actor(request, "read:*")
        if err_code:
            return _auth_err(err_code)
        rec = await asyncio.to_thread(get_swarm_orchestrator().get_swarm, swarm_id)
        if rec is None:
            return JSONResponse({"error": "not_found", "swarm_id": swarm_id}, status_code=404)
        caller_ws, is_unrestricted = _caller_workspace(actor)
        if not is_unrestricted and rec.workspace_id != caller_ws:
            return JSONResponse({"error": "forbidden"}, status_code=403)
        return JSONResponse({"swarm": asdict(rec)})

    @router.get("/api/swarms/{swarm_id}/stream")
    async def api_stream_swarm(swarm_id: str, request: Request):
        from openprogram.interfaces.server.rbac import authorize_route_actor

        actor, _, err_code = authorize_route_actor(request, "chat:read")
        if err_code:
            return _auth_err(err_code)
        orch = get_swarm_orchestrator()
        rec = await asyncio.to_thread(orch.get_swarm, swarm_id)
        if rec is None:
            return JSONResponse({"error": "not_found", "swarm_id": swarm_id}, status_code=404)
        caller_ws, is_unrestricted = _caller_workspace(actor)
        if not is_unrestricted and rec.workspace_id != caller_ws:
            return JSONResponse({"error": "forbidden"}, status_code=403)
        after_seq = parse_last_event_id(request.headers.get("last-event-id"))
        if after_seq <= 0:
            after_seq = parse_last_event_id(request.query_params.get("after_seq"))
        once = str(request.query_params.get("once") or "").strip().lower() in {"1", "true", "yes"}
        close_terminal = str(request.query_params.get("close_on_terminal") or "").strip().lower() in {"1", "true", "yes"}
        channel = swarm_channel(rec.workspace_id, swarm_id)
        bus = get_live_event_bus()
        try:
            slot_ws = bus.acquire_stream_slot(rec.workspace_id)
        except SSEConnectionLimitError as exc:
            return JSONResponse({"error": str(exc)}, status_code=429)
        return StreamingResponse(
            bus.stream_sse(
                channel,
                after_seq=after_seq,
                workspace_id=slot_ws,
                slot_acquired=True,
                once=once,
                close_on_terminal=close_terminal,
                is_disconnected=request.is_disconnected,
                adapter=getattr(orch, "_adapter", None),
                is_terminal=lambda env: str(env.get("type") or "") in {"swarm.completed", "swarm.cancelled", "swarm.failed"},
            ),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    @router.post("/api/swarms/{swarm_id}/cancel")
    async def api_cancel_swarm(swarm_id: str, request: Request):
        from openprogram.interfaces.server.rbac import authorize_route_actor

        actor, _, err_code = authorize_route_actor(request, "chat:write")
        if err_code:
            return _auth_err(err_code)
        orch = get_swarm_orchestrator()
        existing = await asyncio.to_thread(orch.get_swarm, swarm_id)
        if existing is None:
            return JSONResponse({"error": "not_found", "swarm_id": swarm_id}, status_code=404)
        caller_ws, is_unrestricted = _caller_workspace(actor)
        if not is_unrestricted and existing.workspace_id != caller_ws:
            return JSONResponse({"error": "forbidden"}, status_code=403)
        rec = await asyncio.to_thread(orch.cancel_swarm, swarm_id)
        return JSONResponse({"swarm": asdict(rec)} if rec is not None else {"error": "not_found"})

    app.include_router(router)


__all__ = ["register"]
