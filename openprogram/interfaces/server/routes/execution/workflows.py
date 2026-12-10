"""Active workflow execution, listing, dead-letter queue, and replay REST routes."""
from __future__ import annotations

import asyncio
from dataclasses import asdict
import json
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, Field

from openprogram.runtime.execution.workflow_engine import get_workflow_engine
from openprogram.state.authority import SCOPED_SPEAKER_KINDS
from openprogram.state.live_events import (
    SSEConnectionLimitError,
    get_live_event_bus,
    parse_last_event_id,
    workflow_channel,
)


def _caller_workspace_wf(actor: dict[str, Any] | None) -> tuple[str, bool]:
    if not isinstance(actor, dict) or not actor:
        return "default", True
    scopes = set(actor.get("scopes") or ())
    unrestricted = (
        actor.get("authority_tier") == "owner"
        and actor.get("speaker_kind") not in SCOPED_SPEAKER_KINDS
    ) or ("*" in scopes)
    ws = actor.get("workspace_id")
    if unrestricted:
        clean_ws = str(ws).strip() if isinstance(ws, str) and ws.strip() else "default"
        return clean_ws, True
    if isinstance(ws, str) and ws.strip():
        return ws.strip(), False
    return "", False


def _actor_can_access_wf_workspace(actor: dict[str, Any] | None, target_ws: str) -> bool:
    caller_ws, is_unrestricted = _caller_workspace_wf(actor)
    if is_unrestricted:
        return True
    if caller_ws:
        return target_ws == caller_ws
    org_id = actor.get("org_id") if isinstance(actor, dict) else None
    if isinstance(org_id, str) and org_id.strip():
        from openprogram.state.org_hierarchy import workspace_belongs_to_org

        return workspace_belongs_to_org(target_ws, org_id.strip())
    return False


def _require_owner_actor(
    request: Request,
    *,
    scope: str = "workflows:read",
) -> tuple[dict[str, Any] | None, str | None, int]:
    from openprogram.interfaces.server.rbac import authorize_route_actor

    return authorize_route_actor(request, scope)


def _auth_err(err_code: int) -> JSONResponse:
    return JSONResponse({"error": "unauthorized" if err_code == 401 else "forbidden"}, status_code=err_code)


_MAX_WF_BODY_BYTES = 256 * 1024


class _BodyTooLargeError(ValueError):
    pass


async def _json_body(request: Request) -> dict[str, Any]:
    raw = await request.body()
    if len(raw) > _MAX_WF_BODY_BYTES:
        raise _BodyTooLargeError("request body too large")
    if not raw or not raw.strip():
        return {}
    parsed = json.loads(raw)
    if not isinstance(parsed, dict):
        raise ValueError("body must be a JSON object")
    return parsed


class WorkflowRunRequest(BaseModel):
    input_data: dict[str, Any] = Field(default_factory=dict)
    session_id: str | None = None
    execution_id: str | None = None
    max_concurrency: int | None = None
    workspace_id: str | None = None


class WorkflowDLQReplayRequest(BaseModel):
    override_input: dict[str, Any] = Field(default_factory=dict)


class WorkflowForkRequest(BaseModel):
    from_step: str
    override_input: dict[str, Any] = Field(default_factory=dict)
    execution_id: str | None = None
    max_concurrency: int | None = None


class WorkflowCancelRequest(BaseModel):
    reason: str | None = None


class WorkflowSignalRequest(BaseModel):
    signal_key: str
    payload: Any = None


class WorkflowQueryRequest(BaseModel):
    query_name: str
    args: dict[str, Any] = Field(default_factory=dict)


_MAX_WF_CTRL_BODY_BYTES = 64 * 1024


def _openapi_body(model_cls: type[BaseModel]) -> dict[str, Any]:
    return {
        "requestBody": {
            "required": True,
            "content": {"application/json": {"schema": model_cls.model_json_schema()}},
        }
    }


def register(app) -> None:
    """Register workflow catalog, execution, and DLQ routes."""
    router = APIRouter()

    @router.get("/api/workflows")
    async def api_list_workflows(request: Request):
        _, _, err_code = _require_owner_actor(request)
        if err_code:
            return _auth_err(err_code)
        defs = get_workflow_engine().registry.list_definitions()
        return JSONResponse({
            "workflows": [
                {
                    "name": d.name,
                    "description": d.description,
                    "max_retries": d.max_retries,
                    "default_max_concurrency": d.default_max_concurrency,
                    "version": d.version,
                }
                for d in defs
            ]
        })

    @router.get("/api/workflows/runs")
    async def api_list_workflow_runs(
        request: Request,
        status: str | None = None,
        workflow_name: str | None = None,
        limit: int = 100,
    ):
        actor, bound_session, err_code = _require_owner_actor(request)
        if err_code:
            return _auth_err(err_code)
        caller_ws, is_unrestricted = _caller_workspace_wf(actor)
        bounded_limit = max(1, min(int(limit), 500))
        runs = await asyncio.to_thread(
            get_workflow_engine().list_runs,
            status=status,
            workflow_name=workflow_name,
            session_id=bound_session,
            workspace_id=None if is_unrestricted else caller_ws,
            limit=bounded_limit,
        )
        return JSONResponse({"runs": [asdict(r) for r in runs]})

    @router.get("/api/workflows/runs/{run_id}/stream")
    async def api_stream_workflow_run(run_id: str, request: Request):
        actor, bound_session, err_code = _require_owner_actor(request)
        if err_code:
            return _auth_err(err_code)
        run_rec = await asyncio.to_thread(get_workflow_engine().get_run, run_id)
        if run_rec is None:
            return JSONResponse({"error": "workflow_run_not_found", "run_id": run_id}, status_code=404)
        if bound_session is not None and run_rec.session_id != bound_session:
            return JSONResponse({"error": "forbidden"}, status_code=403)
        caller_ws, is_unrestricted = _caller_workspace_wf(actor)
        if not is_unrestricted and run_rec.workspace_id != caller_ws:
            return JSONResponse({"error": "forbidden"}, status_code=403)
        after_seq = parse_last_event_id(request.headers.get("last-event-id"))
        if after_seq <= 0:
            after_seq = parse_last_event_id(request.query_params.get("after_seq"))
        once = str(request.query_params.get("once") or "").strip().lower() in {"1", "true", "yes"}
        close_terminal = str(request.query_params.get("close_on_terminal") or "").strip().lower() in {"1", "true", "yes"}
        ws_key = str(run_rec.workspace_id or "default").strip() or "default"
        channel = workflow_channel(ws_key, run_id)
        bus = get_live_event_bus()
        try:
            slot_ws = bus.acquire_stream_slot(ws_key)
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
                is_terminal=lambda env: str(env.get("type") or "") in {
                    "workflow_completed",
                    "workflow_dead_lettered",
                    "workflow_suspended",
                    "workflow_failed",
                    "workflow_cancelled",
                },
            ),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    @router.post("/api/workflows/{name}/run", openapi_extra=_openapi_body(WorkflowRunRequest))
    async def api_run_workflow(name: str, request: Request):
        actor, bound_session, err_code = _require_owner_actor(request, scope="workflows:run")
        if err_code:
            return _auth_err(err_code)
        caller_ws, is_unrestricted = _caller_workspace_wf(actor)
        org_id = actor.get("org_id") if isinstance(actor, dict) and isinstance(actor.get("org_id"), str) else None
        try:
            body = await _json_body(request)
        except _BodyTooLargeError as exc:
            return JSONResponse({"error": str(exc)}, status_code=413)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        raw_ws = body.get("workspace_id")
        if raw_ws is not None and not isinstance(raw_ws, str):
            return JSONResponse({"error": "workspace_id must be a string"}, status_code=400)
        req_ws = raw_ws.strip() if isinstance(raw_ws, str) and raw_ws.strip() else None
        if raw_ws is not None and req_ws is None:
            return JSONResponse({"error": "workspace_id must be non-empty"}, status_code=400)
        if is_unrestricted:
            eff_ws = req_ws or caller_ws or "default"
        elif caller_ws:
            if req_ws is not None and req_ws != caller_ws:
                return JSONResponse({"error": "forbidden"}, status_code=403)
            eff_ws = caller_ws
        else:
            if req_ws is None or not await asyncio.to_thread(_actor_can_access_wf_workspace, actor, req_ws):
                return JSONResponse({"error": "forbidden"}, status_code=403)
            eff_ws = req_ws
        input_data = body.get("input_data")
        if input_data is not None and not isinstance(input_data, dict):
            return JSONResponse({"error": "input_data must be a JSON object"}, status_code=400)
        session_id = str(body.get("session_id") or bound_session or "workflow").strip() or "workflow"
        if bound_session is not None and session_id != bound_session:
            return JSONResponse({"error": "forbidden"}, status_code=403)
        execution_id = body.get("execution_id")
        if execution_id is not None and not isinstance(execution_id, str):
            return JSONResponse({"error": "execution_id must be a string"}, status_code=400)
        raw_conc = body.get("max_concurrency")
        max_concurrency: int | None = None
        if raw_conc is not None:
            if isinstance(raw_conc, bool) or not isinstance(raw_conc, int) or raw_conc < 1:
                return JSONResponse({"error": "max_concurrency must be an integer >= 1"}, status_code=400)
            max_concurrency = raw_conc
        from openprogram.state.abac_policy import get_abac_policy_engine

        abac = get_abac_policy_engine()
        try:
            if abac.has_active_policies():
                dec = await asyncio.to_thread(
                    abac.evaluate,
                    actor=actor if isinstance(actor, dict) else {"workspace_id": eff_ws, "org_id": org_id},
                    action="workflow:run",
                    resource={"workflow_name": name, "session_id": session_id},
                    workspace_id=eff_ws,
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
        from openprogram.runtime.execution.store.shared import ExecutionConflict

        try:
            run_rec = await get_workflow_engine().start(
                name,
                input_data=input_data,
                execution_id=execution_id,
                session_id=session_id,
                workspace_id=eff_ws,
                max_concurrency=max_concurrency,
            )
        except KeyError as exc:
            return JSONResponse({"error": str(exc)}, status_code=404)
        except ExecutionConflict as exc:
            return JSONResponse({"error": str(exc)}, status_code=409)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        return JSONResponse({"ok": True, "run": asdict(run_rec)}, status_code=201)

    @router.get("/api/workflows/dlq")
    async def api_list_workflow_dlq(
        request: Request,
        status: str | None = None,
        limit: int = 100,
    ):
        actor, bound_session, err_code = _require_owner_actor(request)
        if err_code:
            return _auth_err(err_code)
        caller_ws, is_unrestricted = _caller_workspace_wf(actor)
        bounded_limit = max(1, min(int(limit), 500))
        items = await asyncio.to_thread(
            get_workflow_engine().list_dlq,
            status=status,
            session_id=bound_session,
            workspace_id=None if is_unrestricted else caller_ws,
            limit=bounded_limit,
        )
        return JSONResponse({"dlq": [asdict(item) for item in items]})

    @router.post("/api/workflows/dlq/{dlq_id}/replay", openapi_extra=_openapi_body(WorkflowDLQReplayRequest))
    async def api_replay_workflow_dlq(dlq_id: str, request: Request):
        actor, bound_session, err_code = _require_owner_actor(request, scope="workflows:replay")
        if err_code:
            return _auth_err(err_code)
        caller_ws, is_unrestricted = _caller_workspace_wf(actor)
        try:
            body = await _json_body(request)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        override_input = body.get("override_input")
        if override_input is not None and not isinstance(override_input, dict):
            return JSONResponse({"error": "override_input must be a JSON object"}, status_code=400)
        if bound_session is not None or not is_unrestricted:
            rec = await asyncio.to_thread(get_workflow_engine()._stores()[1].get_dlq, dlq_id)
            if rec is None:
                return JSONResponse({"error": f"unknown DLQ item: {dlq_id}"}, status_code=404)
            if bound_session is not None and rec.session_id != bound_session:
                return JSONResponse({"error": "forbidden"}, status_code=403)
            if not is_unrestricted and rec.workspace_id != caller_ws:
                return JSONResponse({"error": "forbidden"}, status_code=403)
        try:
            run_rec = await get_workflow_engine().replay_dlq(
                dlq_id,
                override_input=override_input,
            )
        except KeyError as exc:
            return JSONResponse({"error": str(exc)}, status_code=404)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=409)
        return JSONResponse({"ok": True, "run": asdict(run_rec)})

    @router.post("/api/workflows/runs/{execution_id}/fork", openapi_extra=_openapi_body(WorkflowForkRequest))
    async def api_fork_workflow_run(execution_id: str, request: Request):
        actor, bound_session, err_code = _require_owner_actor(request, scope="workflows:run")
        if err_code:
            return _auth_err(err_code)
        caller_ws, is_unrestricted = _caller_workspace_wf(actor)
        org_id = actor.get("org_id") if isinstance(actor, dict) and isinstance(actor.get("org_id"), str) else None
        try:
            body = await _json_body(request)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

        from_step = str(body.get("from_step") or "").strip()
        if not from_step:
            return JSONResponse({"error": "from_step is required"}, status_code=400)
        override_input = body.get("override_input")
        if override_input is not None and not isinstance(override_input, dict):
            return JSONResponse({"error": "override_input must be a JSON object"}, status_code=400)
        new_eid = body.get("execution_id")
        if new_eid is not None and not isinstance(new_eid, str):
            return JSONResponse({"error": "execution_id must be a string"}, status_code=400)
        raw_conc = body.get("max_concurrency")
        max_conc: int | None = None
        if raw_conc is not None:
            if isinstance(raw_conc, bool) or not isinstance(raw_conc, int) or raw_conc < 1:
                return JSONResponse({"error": "max_concurrency must be an integer >= 1"}, status_code=400)
            max_conc = raw_conc

        engine = get_workflow_engine()
        src_run = await asyncio.to_thread(engine._stores()[1].get_run, execution_id)
        if src_run is None:
            return JSONResponse({"error": f"unknown workflow execution: {execution_id}"}, status_code=404)
        if bound_session is not None and src_run.session_id != bound_session:
            return JSONResponse({"error": "forbidden"}, status_code=403)
        if not await asyncio.to_thread(_actor_can_access_wf_workspace, actor, src_run.workspace_id):
            return JSONResponse({"error": "forbidden"}, status_code=403)

        from openprogram.state.abac_policy import get_abac_policy_engine

        abac = get_abac_policy_engine()
        try:
            if abac.has_active_policies():
                dec = await asyncio.to_thread(
                    abac.evaluate,
                    actor=actor if isinstance(actor, dict) else {"workspace_id": src_run.workspace_id, "org_id": org_id},
                    action="workflow:run",
                    resource={"workflow_name": src_run.workflow_name, "fork_from": from_step},
                    workspace_id=src_run.workspace_id,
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

        try:
            run_rec = await engine.fork_from_step(
                execution_id,
                from_step=from_step,
                override_input=override_input,
                new_execution_id=new_eid,
                workspace_id=src_run.workspace_id,
                max_concurrency=max_conc,
            )
        except KeyError as exc:
            return JSONResponse({"error": str(exc)}, status_code=404)
        except FileExistsError as exc:
            return JSONResponse({"error": str(exc)}, status_code=409)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

        from openprogram.state.audit_chain import get_audit_chain_store

        await asyncio.to_thread(
            get_audit_chain_store().append,
            category="workflow",
            action="workflow.forked",
            outcome="success",
            actor_principal=actor.get("principal_id") if isinstance(actor, dict) else None,
            workspace_id=run_rec.workspace_id,
            resource=run_rec.execution_id,
            metadata={"source_execution_id": execution_id, "from_step": from_step},
        )
        return JSONResponse({"ok": True, "run": asdict(run_rec)}, status_code=201)

    @router.get("/api/workflows/{name}/diagram")
    async def api_workflow_diagram(name: str, request: Request, run_id: str | None = None):
        actor, bound_session, err_code = _require_owner_actor(request)
        if err_code:
            return _auth_err(err_code)
        engine = get_workflow_engine()
        run_input: dict[str, Any] | None = None
        if run_id:
            src_run = await asyncio.to_thread(engine._stores()[1].get_run, run_id)
            if src_run is None:
                return JSONResponse({"error": f"unknown workflow execution: {run_id}"}, status_code=404)
            if src_run.workflow_name != name:
                return JSONResponse({"error": f"run {run_id!r} belongs to another workflow"}, status_code=400)
            if bound_session is not None and src_run.session_id != bound_session:
                return JSONResponse({"error": "forbidden"}, status_code=403)
            if not await asyncio.to_thread(_actor_can_access_wf_workspace, actor, src_run.workspace_id):
                return JSONResponse({"error": "forbidden"}, status_code=403)
            run_input = dict(src_run.input_data)
        try:
            diagram = await asyncio.to_thread(engine.export_diagram, name, input_data=run_input, run_id=run_id)
        except KeyError as exc:
            return JSONResponse({"error": str(exc)}, status_code=404)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        return JSONResponse(diagram)

    async def _bounded_json_body(request: Request) -> tuple[dict[str, Any] | None, JSONResponse | None]:
        raw = await request.body()
        if len(raw) > _MAX_WF_CTRL_BODY_BYTES:
            return None, JSONResponse({"error": "request body too large"}, status_code=413)
        if not raw or not raw.strip():
            return {}, None
        try:
            parsed = json.loads(raw)
        except ValueError as exc:
            return None, JSONResponse({"error": f"invalid JSON: {exc}"}, status_code=400)
        if not isinstance(parsed, dict):
            return None, JSONResponse({"error": "body must be a JSON object"}, status_code=400)
        return parsed, None

    @router.post("/api/workflows/runs/{execution_id}/cancel", openapi_extra=_openapi_body(WorkflowCancelRequest))
    async def api_cancel_workflow_run(execution_id: str, request: Request):
        actor, bound_session, err_code = _require_owner_actor(request, scope="workflows:run")
        if err_code:
            return _auth_err(err_code)
        body, berr = await _bounded_json_body(request)
        if berr is not None:
            return berr
        assert body is not None
        try:
            req_model = WorkflowCancelRequest.model_validate(body)
        except Exception as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

        engine = get_workflow_engine()
        run_rec = await asyncio.to_thread(engine.get_run, execution_id)
        if run_rec is None:
            return JSONResponse({"error": f"unknown workflow execution: {execution_id}"}, status_code=404)
        if bound_session is not None and run_rec.session_id != bound_session:
            return JSONResponse({"error": "forbidden"}, status_code=403)
        if not await asyncio.to_thread(_actor_can_access_wf_workspace, actor, run_rec.workspace_id):
            return JSONResponse({"error": "forbidden"}, status_code=403)

        try:
            cancelled = await engine.cancel_run(
                execution_id,
                reason=str(req_model.reason or "cancelled_by_user").strip() or "cancelled_by_user",
            )
        except KeyError as exc:
            return JSONResponse({"error": str(exc)}, status_code=404)
        from openprogram.state.audit_chain import get_audit_chain_store

        await asyncio.to_thread(
            get_audit_chain_store().append,
            category="workflow",
            action="workflow.cancelled",
            outcome="success",
            actor_principal=actor.get("principal_id") if isinstance(actor, dict) else None,
            workspace_id=cancelled.workspace_id,
            resource=cancelled.execution_id,
            metadata={"reason": cancelled.last_error},
        )
        return JSONResponse({"ok": True, "run": asdict(cancelled)})

    @router.post("/api/workflows/runs/{execution_id}/signal", openapi_extra=_openapi_body(WorkflowSignalRequest))
    async def api_signal_workflow_run(execution_id: str, request: Request):
        actor, bound_session, err_code = _require_owner_actor(request, scope="workflows:run")
        if err_code:
            return _auth_err(err_code)
        body, berr = await _bounded_json_body(request)
        if berr is not None:
            return berr
        assert body is not None
        try:
            req_model = WorkflowSignalRequest.model_validate(body)
        except Exception as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        signal_key = str(req_model.signal_key or "").strip()
        if not signal_key:
            return JSONResponse({"error": "signal_key must be non-empty"}, status_code=400)

        engine = get_workflow_engine()
        run_rec = await asyncio.to_thread(engine.get_run, execution_id)
        if run_rec is None:
            return JSONResponse({"error": f"unknown workflow execution: {execution_id}"}, status_code=404)
        if bound_session is not None and run_rec.session_id != bound_session:
            return JSONResponse({"error": "forbidden"}, status_code=403)
        if not await asyncio.to_thread(_actor_can_access_wf_workspace, actor, run_rec.workspace_id):
            return JSONResponse({"error": "forbidden"}, status_code=403)

        try:
            resumed = await engine.resume_from_signal(execution_id, signal_key, payload=req_model.payload)
        except KeyError as exc:
            return JSONResponse({"error": str(exc)}, status_code=404)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=409)

        from openprogram.state.audit_chain import get_audit_chain_store

        await asyncio.to_thread(
            get_audit_chain_store().append,
            category="workflow",
            action="workflow.signaled",
            outcome="success",
            actor_principal=actor.get("principal_id") if isinstance(actor, dict) else None,
            workspace_id=resumed.workspace_id,
            resource=resumed.execution_id,
            metadata={"signal_key": signal_key, "status": resumed.status},
        )
        return JSONResponse({"ok": True, "run": asdict(resumed)})

    @router.post("/api/workflows/runs/{execution_id}/query", openapi_extra=_openapi_body(WorkflowQueryRequest))
    async def api_query_workflow_run(execution_id: str, request: Request):
        actor, bound_session, err_code = _require_owner_actor(request, scope="workflows:read")
        if err_code:
            return _auth_err(err_code)
        body, berr = await _bounded_json_body(request)
        if berr is not None:
            return berr
        assert body is not None
        try:
            req_model = WorkflowQueryRequest.model_validate(body)
        except Exception as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        qname = str(req_model.query_name or "").strip()
        if not qname:
            return JSONResponse({"error": "query_name must be non-empty"}, status_code=400)

        engine = get_workflow_engine()
        run_rec = await asyncio.to_thread(engine.get_run, execution_id)
        if run_rec is None:
            return JSONResponse({"error": f"unknown workflow execution: {execution_id}"}, status_code=404)
        if bound_session is not None and run_rec.session_id != bound_session:
            return JSONResponse({"error": "forbidden"}, status_code=403)
        if not await asyncio.to_thread(_actor_can_access_wf_workspace, actor, run_rec.workspace_id):
            return JSONResponse({"error": "forbidden"}, status_code=403)

        try:
            res = await asyncio.to_thread(engine.query_run, execution_id, qname, req_model.args)
        except KeyError as exc:
            return JSONResponse({"error": str(exc)}, status_code=404)
        except Exception as exc:
            return JSONResponse({"error": f"query handler error: {type(exc).__name__}: {exc}"}, status_code=400)
        try:
            safe_res = json.loads(json.dumps(res, default=str, allow_nan=False))
        except ValueError as exc:
            return JSONResponse({"error": f"non-serializable query result: {exc}"}, status_code=400)
        return JSONResponse({"ok": True, "execution_id": execution_id, "query_name": qname, "result": safe_res})

    @router.delete("/api/workflows/{name}/cache")
    async def api_invalidate_workflow_cache(
        name: str,
        request: Request,
        step_name: str | None = None,
        workspace_id: str | None = None,
    ):
        actor, _, err_code = _require_owner_actor(request, scope="workflows:run")
        if err_code:
            return _auth_err(err_code)
        caller_ws, _ = _caller_workspace_wf(actor)
        eff_ws = (
            str(workspace_id).strip()
            if isinstance(workspace_id, str) and workspace_id.strip()
            else caller_ws
        )
        if not eff_ws:
            return JSONResponse({"error": "forbidden"}, status_code=403)
        if not await asyncio.to_thread(_actor_can_access_wf_workspace, actor, eff_ws):
            return JSONResponse({"error": "forbidden"}, status_code=403)

        from openprogram.state.step_cache import get_workflow_step_cache_store

        invalidated = await asyncio.to_thread(
            get_workflow_step_cache_store().invalidate,
            workspace_id=eff_ws,
            workflow_name=name,
            step_name=step_name,
        )
        return JSONResponse(
            {
                "ok": True,
                "workflow_name": name,
                "workspace_id": eff_ws,
                "invalidated": invalidated,
            }
        )

    app.include_router(router)


__all__ = ["register"]
