"""REST & SSE routes for Speculative Best-of-N / Tree-Search Execution & Auto-Selection."""
from __future__ import annotations

import asyncio
import json
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, StreamingResponse

from openprogram.interfaces.server.rbac import authorize_route_actor
from openprogram.runtime.execution.speculative_search import (
    SpeculativeSearchConfig,
    get_speculative_search_orchestrator,
)
from openprogram.state.authority import SCOPED_SPEAKER_KINDS


def _caller_tenant(actor: dict[str, Any] | None) -> tuple[str, str | None, bool]:
    if not isinstance(actor, dict):
        return "default", None, True
    ws = str(actor.get("workspace_id") or "default").strip() or "default"
    org = str(actor.get("org_id")).strip() if isinstance(actor.get("org_id"), str) and actor.get("org_id").strip() else None
    unrestricted = actor.get("speaker_kind") not in SCOPED_SPEAKER_KINDS or "*" in (actor.get("scopes") or ())
    return ws, org, unrestricted


def _authorize_any(request: Request, *scopes: str) -> tuple[dict[str, Any] | None, JSONResponse | None]:
    last_code = 403
    for scope in scopes:
        actor, _session, err_code = authorize_route_actor(request, scope)
        if err_code == 0 and actor is not None:
            return actor, None
        if err_code == 401:
            last_code = 401
    return None, JSONResponse({"error": "unauthorized" if last_code == 401 else "forbidden"}, status_code=last_code)


_MAX_SPECULATIVE_BODY_BYTES = 256 * 1024


async def _json_obj(request: Request) -> tuple[dict[str, Any] | None, JSONResponse | None]:
    raw_cl = request.headers.get("content-length")
    if raw_cl and raw_cl.strip().isdigit() and int(raw_cl.strip()) > _MAX_SPECULATIVE_BODY_BYTES:
        return None, JSONResponse({"error": "request body exceeds 256 KiB limit"}, status_code=413)
    buf = bytearray()
    async for chunk in request.stream():
        if len(buf) + len(chunk) > _MAX_SPECULATIVE_BODY_BYTES:
            return None, JSONResponse({"error": "request body exceeds 256 KiB limit"}, status_code=413)
        buf.extend(chunk)
    raw = bytes(buf)
    if not raw or not raw.strip():
        return {}, None
    try:
        obj = json.loads(raw)
    except ValueError as exc:
        return None, JSONResponse({"error": f"invalid JSON: {exc}"}, status_code=400)
    if not isinstance(obj, dict):
        return None, JSONResponse({"error": "body must be a JSON object"}, status_code=400)
    return obj, None


def _build_default_hooks(
    *,
    cfg: SpeculativeSearchConfig,
    workspace_id: str,
) -> tuple[Any, Any, Any, Any, Any, Any, Any]:
    from openprogram.runtime.evals.statistics_and_judge import build_pairwise_arena_judge
    from openprogram.runtime.execution.speculative_agent_executor import (
        SpeculativeAgentExecutor,
        build_sandbox_winner_promoter,
    )

    forker = None
    deleter = None
    resolver = None
    releaser = None
    sandbox_exec_fn = None
    sandbox_patch_fn = None
    promoter = None

    if cfg.base_sandbox_id:
        from openprogram.operations.sandbox_manager import get_sandbox_manager

        mgr = get_sandbox_manager()

        async def _fork(ctx: dict[str, Any]) -> dict[str, Any]:
            return await asyncio.to_thread(
                mgr.fork_live_sandbox,
                str(ctx["sandbox_id"]),
                checkpoint_id=ctx.get("checkpoint_id"),
                workspace_id=workspace_id,
            )

        async def _delete(sbx_id: str, sbx_ws: str) -> bool:
            return await asyncio.to_thread(mgr.delete_sandbox, sbx_id, workspace_id=sbx_ws)

        async def _exec(sbx_id: str, command: str, sbx_ws: str) -> dict[str, Any]:
            return await asyncio.to_thread(mgr.exec_command, sbx_id, command, workspace_id=sbx_ws)

        async def _patch(sbx_id: str, patch: str, check: bool, sbx_ws: str) -> dict[str, Any] | None:
            return await asyncio.to_thread(mgr.apply_patch, sbx_id, patch, check, sbx_ws)

        forker = _fork
        deleter = _delete
        sandbox_exec_fn = _exec
        sandbox_patch_fn = _patch
        promoter = build_sandbox_winner_promoter(sandbox_exec_fn=_exec, sandbox_patch_fn=_patch)

    if cfg.placement is not None:
        from openprogram.operations.mesh.scheduler import get_mesh_compute_scheduler

        sched = get_mesh_compute_scheduler()

        async def _resolve(ctx: dict[str, Any]) -> dict[str, Any]:
            job_id = f"{ctx['search_id']}:{ctx['branch_id']}"
            dec = await asyncio.to_thread(
                sched.schedule, ctx["placement"], job_id=job_id, workspace_id=workspace_id, reserve=True
            )
            return dec.to_dict()

        async def _release(lease_id: str) -> Any:
            return await asyncio.to_thread(sched.release, lease_id)

        resolver = _resolve
        releaser = _release

    executor = (
        None
        if cfg.execution_mode == "dry_run"
        else SpeculativeAgentExecutor(
            sandbox_exec_fn=sandbox_exec_fn,
            sandbox_patch_fn=sandbox_patch_fn,
            test_command=cfg.test_command,
            verify_paths=cfg.verify_paths,
            system_prompt=cfg.system_prompt,
            execution_mode=cfg.execution_mode,
        )
    )
    pairwise_judge_fn = build_pairwise_arena_judge()
    return forker, deleter, resolver, releaser, executor, pairwise_judge_fn, promoter


def register(app) -> None:
    """Mount Wave 21D speculative search & branch selection REST/SSE routes."""
    router = APIRouter(tags=["execution"])

    @router.post("/api/executions/speculative")
    async def post_speculative_search(request: Request):
        actor, err = _authorize_any(request, "executions:write", "workflows:run")
        if err is not None:
            return err
        ws, org, unrestricted = _caller_tenant(actor)
        body, jerr = await _json_obj(request)
        if jerr is not None:
            return jerr
        assert body is not None

        req_ws = body.get("workspace_id")
        if isinstance(req_ws, str) and req_ws.strip():
            if not unrestricted and req_ws.strip() != ws:
                return JSONResponse({"error": "forbidden"}, status_code=403)
            ws = req_ws.strip()

        try:
            cfg = SpeculativeSearchConfig.from_dict(body)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

        if cfg.base_sandbox_id:
            _, sbx_err = _authorize_any(request, "sandboxes:manage", "sandboxes:write")
            if sbx_err is not None:
                return sbx_err
            from openprogram.interfaces.server.routes.execution.sandboxes import _enforce_sandbox_abac

            abac_err = await _enforce_sandbox_abac(
                actor,
                action="sandbox:fork",
                resource={"sandbox_id": cfg.base_sandbox_id},
                workspace_id=ws,
                org_id=org,
            )
            if abac_err is not None:
                return abac_err
        if cfg.placement is not None:
            _, mesh_err = _authorize_any(request, "mesh:admin")
            if mesh_err is not None:
                return mesh_err

        forker, deleter, resolver, releaser, executor, pairwise_judge_fn, promoter = _build_default_hooks(
            cfg=cfg,
            workspace_id=ws,
        )
        orch = get_speculative_search_orchestrator()
        try:
            result = await orch.run_search(
                cfg,
                workspace_id=ws,
                org_id=org,
                session_id=body.get("session_id"),
                parent_execution_id=body.get("parent_execution_id"),
                executor=executor,
                sandbox_forker=forker,
                sandbox_deleter=deleter,
                placement_resolver=resolver,
                placement_releaser=releaser,
                pairwise_judge_fn=pairwise_judge_fn,
                winner_promoter=promoter,
            )
            return JSONResponse(result)
        except FileNotFoundError as exc:
            return JSONResponse({"error": str(exc)}, status_code=404)
        except (ValueError, RuntimeError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

    @router.get("/api/executions/speculative")
    async def list_speculative_searches(request: Request, status: str | None = None, limit: int = 50):
        actor, err = _authorize_any(request, "executions:read", "read:*")
        if err is not None:
            return err
        ws, _org, unrestricted = _caller_tenant(actor)
        st = get_speculative_search_orchestrator().store()
        runs = await asyncio.to_thread(
            st.list_runs,
            workspace_id=None if unrestricted else ws,
            status=status,
            limit=limit,
        )
        return JSONResponse({"runs": runs})

    @router.get("/api/executions/speculative/{search_id}")
    async def get_speculative_search(search_id: str, request: Request):
        actor, err = _authorize_any(request, "executions:read", "read:*")
        if err is not None:
            return err
        ws, _org, unrestricted = _caller_tenant(actor)
        st = get_speculative_search_orchestrator().store()
        run = await asyncio.to_thread(st.get_run, search_id, workspace_id=None if unrestricted else ws)
        if run is None:
            return JSONResponse({"error": "speculative_search_not_found"}, status_code=404)
        branches = await asyncio.to_thread(st.list_branches, search_id)
        return JSONResponse({"run": run, "branches": branches, "selection_report": run.get("selection_report") or {}})

    @router.get("/api/executions/speculative/{search_id}/events")
    async def stream_speculative_search_events(search_id: str, request: Request):
        actor, err = _authorize_any(request, "executions:read", "read:*")
        if err is not None:
            return err
        ws, _org, unrestricted = _caller_tenant(actor)
        orch = get_speculative_search_orchestrator()
        run = await asyncio.to_thread(orch.store().get_run, search_id, workspace_id=None if unrestricted else ws)
        if run is None:
            return JSONResponse({"error": "speculative_search_not_found"}, status_code=404)

        async def _stream():
            async for ev in orch.stream_events(search_id):
                if await request.is_disconnected():
                    break
                ev_type = str(ev.get("type") or "speculative.event").replace("\r", "").replace("\n", "")
                yield f"event: {ev_type}\ndata: {json.dumps(ev)}\n\n"

        return StreamingResponse(
            _stream(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache"},
        )

    @router.post("/api/executions/speculative/{search_id}/promote/{branch_id}")
    async def promote_speculative_branch(search_id: str, branch_id: str, request: Request):
        actor, err = _authorize_any(request, "executions:write", "workflows:run")
        if err is not None:
            return err
        ws, _org, unrestricted = _caller_tenant(actor)
        orch = get_speculative_search_orchestrator()
        try:
            res = await asyncio.to_thread(
                orch.promote_branch,
                search_id,
                branch_id,
                workspace_id=None if unrestricted else ws,
            )
            return JSONResponse(res)
        except FileNotFoundError as exc:
            return JSONResponse({"error": str(exc)}, status_code=404)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

    @router.post("/api/executions/speculative/{search_id}/cancel")
    async def cancel_speculative_search(search_id: str, request: Request):
        actor, err = _authorize_any(request, "executions:write", "workflows:run")
        if err is not None:
            return err
        ws, _org, unrestricted = _caller_tenant(actor)
        orch = get_speculative_search_orchestrator()
        try:
            res = await asyncio.to_thread(
                orch.cancel_search,
                search_id,
                workspace_id=None if unrestricted else ws,
            )
            return JSONResponse(res)
        except FileNotFoundError as exc:
            return JSONResponse({"error": str(exc)}, status_code=404)

    app.include_router(router)


__all__ = ["register"]
