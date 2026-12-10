"""REST routes for Distilled Playbooks, Statistical Promotion Gates & Empirical Telemetry."""
from __future__ import annotations

import asyncio
import json
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from openprogram.interfaces.server.rbac import authorize_route_actor
from openprogram.runtime.evals.playbook_distiller import PlaybookDistiller
from openprogram.state.authority import SCOPED_SPEAKER_KINDS
from openprogram.state.playbook_store import get_playbook_store, render_skill_markdown

_MAX_PLAYBOOK_BODY_BYTES = 256 * 1024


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


async def _json_obj(request: Request) -> tuple[dict[str, Any] | None, JSONResponse | None]:
    raw_cl = request.headers.get("content-length")
    if raw_cl and raw_cl.strip().isdigit() and int(raw_cl.strip()) > _MAX_PLAYBOOK_BODY_BYTES:
        return None, JSONResponse({"error": "request body exceeds 256 KiB limit"}, status_code=413)
    buf = bytearray()
    async for chunk in request.stream():
        if len(buf) + len(chunk) > _MAX_PLAYBOOK_BODY_BYTES:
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


def _resolve_target_workspace(body: dict[str, Any], actor_ws: str, unrestricted: bool) -> tuple[str | None, JSONResponse | None]:
    req_ws = body.get("workspace_id")
    if isinstance(req_ws, str) and req_ws.strip():
        clean = req_ws.strip()
        if not unrestricted and clean != actor_ws:
            return None, JSONResponse({"error": "forbidden"}, status_code=403)
        return clean, None
    return actor_ws, None


def register(app) -> None:
    """Mount Wave 22B procedural playbook distillation, promotion gate & telemetry routes."""
    router = APIRouter(tags=["catalog"])

    @router.post("/api/playbooks/distill")
    async def distill_playbook_route(request: Request):
        actor, err = _authorize_any(request, "evals:write", "executions:write", "workflows:run")
        if err is not None:
            return err
        ws, org, unrestricted = _caller_tenant(actor)
        body, jerr = await _json_obj(request)
        if jerr is not None:
            return jerr
        assert body is not None

        eff_ws, ws_err = _resolve_target_workspace(body, ws, unrestricted)
        if ws_err is not None:
            return ws_err
        assert eff_ws is not None

        distiller = PlaybookDistiller()
        try:
            dedup_raw = body.get("dedup_threshold", 0.88)
            if isinstance(dedup_raw, bool) or not isinstance(dedup_raw, (int, float)):
                return JSONResponse({"error": "dedup_threshold must be numeric"}, status_code=400)
            dedup = max(0.5, min(1.0, float(dedup_raw)))

            if body.get("search_id"):
                pb = await asyncio.to_thread(
                    distiller.distill_from_speculative_run,
                    str(body["search_id"]).strip(),
                    workspace_id=eff_ws,
                    org_id=org,
                    dedup_threshold=dedup,
                )
            elif body.get("execution_id"):
                from openprogram.runtime.execution import default_store
                from openprogram.runtime.execution.projections.public import project_id_for_session
                from openprogram.runtime.execution.trajectory import export_execution_trajectory

                ex_id = str(body["execution_id"]).strip()
                exec_store = default_store()
                ex_rec = await asyncio.to_thread(exec_store.get_execution, ex_id)
                if ex_rec is None:
                    return JSONResponse({"error": "execution_not_found"}, status_code=404)
                if not unrestricted:
                    rec_ws = str(getattr(ex_rec, "workspace_id", "") or "").strip()
                    if not rec_ws and getattr(ex_rec, "session_id", None):
                        rec_ws = str(await asyncio.to_thread(project_id_for_session, ex_rec.session_id) or "").strip()
                    if rec_ws != eff_ws:
                        return JSONResponse({"error": "execution_not_found"}, status_code=404)
                bundle = await asyncio.to_thread(export_execution_trajectory, exec_store, ex_id)
                pb = await asyncio.to_thread(
                    distiller.distill_from_trajectory,
                    bundle,
                    workspace_id=eff_ws,
                    org_id=org,
                    title=body.get("title"),
                    prompt=str(body.get("prompt") or ""),
                    dedup_threshold=dedup,
                )
            elif isinstance(body.get("steps"), list) and body["steps"]:
                pb = await asyncio.to_thread(
                    distiller.distill_from_steps,
                    workspace_id=eff_ws,
                    org_id=org,
                    title=str(body.get("title") or body.get("prompt") or "Distilled Playbook"),
                    prompt=str(body.get("prompt") or ""),
                    steps=body["steps"],
                    preconditions=body.get("preconditions") or (),
                    verification_contract=body.get("verification_contract"),
                    source_ids=body.get("source_ids") or (),
                    dedup_threshold=dedup,
                )
            else:
                return JSONResponse(
                    {"error": "provide one of search_id, execution_id, or non-empty steps"},
                    status_code=400,
                )
            return JSONResponse({"playbook": pb, "skill_markdown": render_skill_markdown(pb)})
        except (FileNotFoundError, KeyError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=404)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

    @router.get("/api/playbooks")
    async def list_playbooks_route(
        request: Request,
        query: str | None = None,
        status: str | None = None,
        limit: int = 50,
    ):
        actor, err = _authorize_any(request, "evals:read", "executions:read", "read:*")
        if err is not None:
            return err
        ws, _org, unrestricted = _caller_tenant(actor)
        st = get_playbook_store()
        if query and query.strip():
            rows = await asyncio.to_thread(
                st.search_playbooks,
                query.strip(),
                workspace_id=ws,
                status=status,
                limit=limit,
            )
        else:
            rows = await asyncio.to_thread(
                st.list_playbooks,
                workspace_id=None if unrestricted else ws,
                status=status,
                limit=limit,
            )
        return JSONResponse({"playbooks": rows})

    @router.post("/api/playbooks")
    async def create_playbook_route(request: Request):
        actor, err = _authorize_any(request, "evals:write", "executions:write")
        if err is not None:
            return err
        ws, org, unrestricted = _caller_tenant(actor)
        body, jerr = await _json_obj(request)
        if jerr is not None:
            return jerr
        assert body is not None
        eff_ws, ws_err = _resolve_target_workspace(body, ws, unrestricted)
        if ws_err is not None:
            return ws_err
        assert eff_ws is not None
        try:
            pb = await asyncio.to_thread(
                get_playbook_store().create_playbook,
                workspace_id=eff_ws,
                org_id=org,
                slug=str(body.get("slug") or body.get("title") or ""),
                title=str(body.get("title") or ""),
                description=str(body.get("description") or ""),
                trigger_keywords=body.get("trigger_keywords") or (),
                steps=body.get("steps") or (),
                preconditions=body.get("preconditions") or (),
                verification_contract=body.get("verification_contract") or {},
                source_ids=body.get("source_ids") or (),
                allowed_tools=body.get("allowed_tools") or (),
                status="draft",
                upsert=bool(body.get("upsert", False)),
            )
            return JSONResponse({"playbook": pb, "skill_markdown": render_skill_markdown(pb)})
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

    @router.get("/api/playbooks/{playbook_id}")
    async def get_playbook_route(playbook_id: str, request: Request):
        actor, err = _authorize_any(request, "evals:read", "executions:read", "read:*")
        if err is not None:
            return err
        ws, _org, unrestricted = _caller_tenant(actor)
        pb = await asyncio.to_thread(
            get_playbook_store().get_playbook,
            playbook_id,
            workspace_id=None if unrestricted else ws,
        )
        if pb is None:
            return JSONResponse({"error": "playbook_not_found"}, status_code=404)
        return JSONResponse({"playbook": pb, "skill_markdown": render_skill_markdown(pb)})

    @router.delete("/api/playbooks/{playbook_id}")
    async def delete_playbook_route(playbook_id: str, request: Request):
        actor, err = _authorize_any(request, "evals:write", "executions:write")
        if err is not None:
            return err
        ws, _org, unrestricted = _caller_tenant(actor)
        deleted = await asyncio.to_thread(
            get_playbook_store().delete_playbook,
            playbook_id,
            workspace_id=None if unrestricted else ws,
        )
        if not deleted:
            return JSONResponse({"error": "playbook_not_found"}, status_code=404)
        return JSONResponse({"deleted": True, "playbook_id": playbook_id})

    @router.post("/api/playbooks/{playbook_id}/promote")
    async def promote_playbook_route(playbook_id: str, request: Request):
        actor, err = _authorize_any(request, "evals:write", "executions:write")
        if err is not None:
            return err
        ws, _org, unrestricted = _caller_tenant(actor)
        body, jerr = await _json_obj(request)
        if jerr is not None:
            return jerr
        assert body is not None

        st = get_playbook_store()
        existing = await asyncio.to_thread(
            st.get_playbook,
            playbook_id,
            workspace_id=None if unrestricted else ws,
        )
        if existing is None:
            return JSONResponse({"error": "playbook_not_found"}, status_code=404)

        try:
            min_pr = body.get("min_pass_rate", 0.7)
            if isinstance(min_pr, bool) or not isinstance(min_pr, (int, float)):
                return JSONResponse({"error": "min_pass_rate must be numeric"}, status_code=400)
            res = await asyncio.to_thread(
                PlaybookDistiller(st).promote_playbook,
                playbook_id,
                workspace_id=str(existing["workspace_id"]),
                baseline_passed=[bool(x) for x in (body.get("baseline_passed") or ())],
                candidate_passed=[bool(x) for x in (body.get("candidate_passed") or ())],
                baseline_scores=body.get("baseline_scores"),
                candidate_scores=body.get("candidate_scores"),
                min_pass_rate=float(min_pr),
                min_pass_power_k=body.get("min_pass_power_k"),
                require_improvement=bool(body.get("require_improvement", False)),
                force=bool(body.get("force", False)),
            )
            if not res["promoted"]:
                return JSONResponse(res, status_code=409)
            return JSONResponse(res)
        except FileNotFoundError as exc:
            return JSONResponse({"error": str(exc)}, status_code=404)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

    @router.post("/api/playbooks/{playbook_id}/executions")
    async def record_playbook_execution_route(playbook_id: str, request: Request):
        actor, err = _authorize_any(request, "evals:write", "executions:write", "workflows:run")
        if err is not None:
            return err
        ws, _org, unrestricted = _caller_tenant(actor)
        body, jerr = await _json_obj(request)
        if jerr is not None:
            return jerr
        assert body is not None

        st = get_playbook_store()
        existing = await asyncio.to_thread(
            st.get_playbook,
            playbook_id,
            workspace_id=None if unrestricted else ws,
        )
        if existing is None:
            return JSONResponse({"error": "playbook_not_found"}, status_code=404)

        try:
            rec = await asyncio.to_thread(
                st.record_execution,
                playbook_id,
                workspace_id=str(existing["workspace_id"]),
                session_id=body.get("session_id"),
                outcome=str(body.get("outcome") or "success"),
                score=body.get("score", 1.0),
                cost_usd=body.get("cost_usd", 0.0),
                latency_ms=body.get("latency_ms", 0.0),
                notes=str(body.get("notes") or ""),
            )
            return JSONResponse({"execution": rec})
        except FileNotFoundError as exc:
            return JSONResponse({"error": str(exc)}, status_code=404)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

    @router.get("/api/playbooks/{playbook_id}/telemetry")
    async def get_playbook_telemetry_route(playbook_id: str, request: Request, limit: int = 50):
        actor, err = _authorize_any(request, "evals:read", "executions:read", "read:*")
        if err is not None:
            return err
        ws, _org, unrestricted = _caller_tenant(actor)
        tel = await asyncio.to_thread(
            get_playbook_store().telemetry,
            playbook_id,
            workspace_id=None if unrestricted else ws,
            limit=limit,
        )
        if tel is None:
            return JSONResponse({"error": "playbook_not_found"}, status_code=404)
        return JSONResponse(tel)

    app.include_router(router)


__all__ = ["register"]
