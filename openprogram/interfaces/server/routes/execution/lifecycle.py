"""Canonical execution command and snapshot endpoints.

Touches server module state heavily: cancel flags, follow-up queues,
running-tasks map. Each handler delegates the actual work to server-
module helpers and only emits the resulting status envelope onto the
event bus (``ws.frame`` → server's WS forwarder).
"""
from __future__ import annotations

import asyncio
import contextlib
from dataclasses import asdict
import logging
from typing import Any, Literal

from fastapi import Request
from fastapi.responses import JSONResponse, PlainTextResponse
from pydantic import BaseModel, Field

from openprogram.runtime.events import emit_ws_frame
from openprogram.state.store.session.conversation_work import run_for_conversation

_log = logging.getLogger(__name__)


class CounterfactualReplayRequest(BaseModel):
    fork_at_step: int = 0
    override_model: str | None = None
    override_prompt: str | None = None
    override_tool_results: dict[str, Any] = Field(default_factory=dict)
    override_params: dict[str, Any] = Field(default_factory=dict)


class LiveForkRequest(BaseModel):
    fork_at_step: int = 0
    mode: Literal["replay", "continue"] = "replay"
    override_model: str | None = None
    override_prompt: str | None = None
    override_tool_results: dict[str, Any] = Field(default_factory=dict)
    override_params: dict[str, Any] = Field(default_factory=dict)
    sandbox_snapshot_id: str | None = None
    sandbox_checkpoint_id: str | None = None


class WorkflowSignalRequest(BaseModel):
    signal_key: str
    payload: Any = None


def _openapi_body(model_cls: type[BaseModel]) -> dict[str, Any]:
    return {
        "requestBody": {
            "required": True,
            "content": {"application/json": {"schema": model_cls.model_json_schema()}},
        }
    }


def _execution_payload(execution, *, event_sequence: int | None = None, jobs_in=None):
    """One execution's public snapshot, with its Job and resource view.

    ``jobs_in`` is a ``jobs.store.session_jobs_reader`` shared by a caller
    that projects many executions: the Job is looked up in the Jobs of the
    execution's session, read once for the whole pass, and an execution
    with no Job there (a foreground turn) is not looked for again.
    """
    from openprogram.runtime.execution import default_store
    from openprogram.runtime.execution.projections.public import execution_snapshot

    resource = None
    job = None
    try:
        from openprogram.runtime.jobs import get_runner

        runner = get_runner()
        if jobs_in is None:
            job = runner.get_job(execution.execution_id)
        else:
            job = next((item for item in jobs_in(execution.session_id)
                        if item.id == execution.execution_id), None)
        view = (runner.get_job_resource_view(execution.execution_id, job=job, jobs_in=jobs_in)
                if job is not None else None)
        # ExecutionSnapshot.resource is the resource projection itself.  The
        # surrounding JobResourceDTO is a separate public view and must not
        # be nested into the snapshot resource field.
        resource = view.resource if view is not None else None
    except Exception:
        # The job runner is optional; the snapshot omits resource/job without
        # it.
        _log.debug(
            "job view unavailable for execution %s", execution.execution_id, exc_info=True)
    return execution_snapshot(
        execution, store=default_store(), resource=resource, job=job,
        job_id=getattr(job, "id", None), event_sequence=event_sequence,
    ).to_dict()


def _actor_and_session(request: Request):
    from openprogram.interfaces.server.owner_auth import OwnerAuthState
    from openprogram.runtime.execution.control.submission import trusted_runtime_actor

    state = request.scope.get("state") if isinstance(request.scope, dict) else None
    bound_session = state.get("session_id") if isinstance(state, dict) else None
    actor = trusted_runtime_actor(request.scope, surface="rest")
    if actor is None and (not isinstance(state, dict) or "authority" not in state):
        auth_state = getattr(request.app.state, "owner_auth", None)
        if auth_state is not None and not isinstance(auth_state, OwnerAuthState):
            actor = getattr(auth_state, "authority", None)
    return actor, bound_session if isinstance(bound_session, str) else None


def _authorize_read(actor, bound_session, execution, action: str, conversation_session_id: str | None = None) -> bool:
    from openprogram.runtime.execution.authorization import ExecutionAuthorizationError, authorize_execution_action
    from openprogram.runtime.execution.projections.public import project_id_for_session

    try:
        if conversation_session_id is not None:
            from openprogram.runtime.execution import default_store
            from openprogram.runtime.execution.conversation_scope import authorize_conversation_execution

            authorize_conversation_execution(actor, action, execution, store=default_store(),
                                             session_id=conversation_session_id, bound_session=bound_session)
            return True
        if bound_session is not None and bound_session != execution.session_id:
            return False
        authorize_execution_action(
            actor or {}, action, execution,
            {"project_id": project_id_for_session(execution.session_id),
             "session_id": execution.session_id},
        )
        return True
    except ExecutionAuthorizationError:
        return False


from openprogram.runtime.execution.projections.public import public_event as _public_event


def register(app):
    @app.get("/api/session/{session_id}/executions")
    def api_session_executions(session_id: str, request: Request):
        """List only authorized canonical executions in the selected session."""
        import time
        from openprogram.runtime.execution import default_store
        from openprogram.runtime.execution.authorization import ExecutionAuthorizationError, authorize_session_action
        from openprogram.runtime.execution.conversation_scope import conversation_execution_scope
        from openprogram.runtime.execution.projections.public import project_id_for_session

        actor, bound_session = _actor_and_session(request)
        if bound_session is not None and bound_session != session_id:
            return JSONResponse({"error": "not_found"}, status_code=404)
        try:
            authorize_session_action(actor, "execution.snapshot", {
                "project_id": project_id_for_session(session_id), "session_id": session_id,
            })
        except ExecutionAuthorizationError:
            return JSONResponse({"error": "not_found"}, status_code=404)
        items = []
        from openprogram.runtime.jobs.store import session_jobs_reader
        from openprogram.runtime.scheduler import task_activity

        store = default_store()
        executions, parents = conversation_execution_scope(store, session_id)
        # Every row's Job, and the helpers under it, come from one read of
        # each session's Jobs instead of a lookup per row.
        jobs_in = session_jobs_reader()
        # The runs a schedule started belong to their task, not to the
        # reader's branches.
        scheduled = {run.execution_id: run.task_id
                      for runs in task_activity.read_runs(session_id, store).values() for run in runs}
        # Membership is proved by this scoped query; principal/action grants
        # above apply to the caller conversation, not every target session.
        for execution in executions:
            snapshot = _execution_payload(execution, jobs_in=jobs_in)
            # Request excerpts are restricted to this authorized conversation;
            # global execution projections never expose input text.
            task_label = task_activity.turn_of(store, execution.execution_id).label
            items.append({
                "kind": "execution", "id": execution.execution_id,
                "execution_id": execution.execution_id, "session_id": execution.session_id,
                "parent_execution_id": parents.get(execution.execution_id),
                "scheduled_task_id": scheduled.get(execution.execution_id),
                "task_label": task_label,
                "label": (snapshot.get("display") or {}).get("label") or "execution",
                "status": execution.status.value,
                "started_at": execution.created_at, "snapshot": snapshot,
                "event_cursor": {
                    "execution_id": execution.execution_id,
                    "next_sequence": int(snapshot.get("event_sequence") or 0) + 1,
                    "snapshot_status_version": execution.status_version,
                },
            })
        from openprogram.runtime.execution.projections.activity_branches import conversation_activity_branches
        branches = conversation_activity_branches(items, conversation_session_id=session_id)
        return JSONResponse({"items": items, "branches": branches, "now": time.time()},
                            headers={"Cache-Control": "no-store"})

    async def _revision(request: Request, body: dict, action: str):
        """Use the same strict revision envelope as the WebSocket surface."""
        from openprogram.runtime.execution import default_store
        from openprogram.runtime.execution.revision_public import (
            RevisionPublicError,
            submit_revision_request,
        )

        actor, bound_session = _actor_and_session(request)
        try:
            state = submit_revision_request(
                default_store(), body, action, actor=actor,
                bound_session=bound_session, surface="rest",
            )
        except RevisionPublicError as exc:
            status = 404 if exc.code == "not_found" else 400 if exc.code.startswith("invalid_") else 409
            return JSONResponse({"error": exc.code}, status_code=status)
        return JSONResponse({**state, "data": state})

    async def _command(request: Request, body: dict, operation: str):
        payload = body or {}
        from openprogram.runtime.execution.control.submission import (
            submit_execution_control,
        )
        from openprogram.interfaces.server.websocket_actions.chat.attachments import prepare_steer_payload

        actor, bound_session = _actor_and_session(request)
        command, execution = await submit_execution_control(
            payload,
            operation,
            actor=actor,
            bound_session=bound_session,
            surface="rest",
            prepare_steer=prepare_steer_payload,
        )
        command_data = command.to_dict() if hasattr(command, "to_dict") else dict(command)
        has_public_snapshot = hasattr(execution, "execution_id")
        update = {
            "type": "execution.command.updated",
            "command": command_data,
        }
        if has_public_snapshot:
            # Reads the execution and job stores: off the event loop.
            execution_data = await run_for_conversation(getattr(execution, "session_id", None), _execution_payload, execution)
            cursor = {
                "execution_id": execution_data.get("execution_id"),
                "next_sequence": int(execution_data.get("event_sequence") or execution_data.get("status_version") or 0) + 1,
                "snapshot_status_version": execution_data.get("status_version"),
            }
            update.update({"execution": execution_data, "event_cursor": cursor})
        emit_ws_frame({**update, "data": update})
        if has_public_snapshot:
            from openprogram.runtime.execution.projections.public import execution_update_frame
            emit_ws_frame(execution_update_frame(execution_data, cursor))
        from openprogram.interfaces.server import server as _s
        if has_public_snapshot and execution_data.get("status") in {"cancelling", "cancelled"}:
            await run_for_conversation(execution_data.get("session_id"), _s._release_session_occupancy_for_execution, execution_data)
        code = 200
        if command_data.get("status") == "rejected":
            code = 404 if command_data.get("rejection_code") == "not_found" else 409
            if command_data.get("rejection_code") == "invalid_command":
                code = 400
        return JSONResponse(content={**update, "data": update}, status_code=code)

    for operation in ("pause", "continue", "step", "steer", "cancel", "fork", "retry"):
        async def endpoint(request: Request, body: dict = None, _operation=operation):
            return await _command(request, body or {}, _operation)

        endpoint.__name__ = f"api_execution_{operation}"
        app.post(f"/api/execution/{operation}")(endpoint)

    for operation, path in (("wait_answer", "answer"), ("wait_decline", "decline")):
        async def endpoint(request: Request, body: dict = None, _operation=operation):
            return await _command(request, body or {}, _operation)

        endpoint.__name__ = f"api_execution_{operation}"
        app.post(f"/api/execution/wait/{path}")(endpoint)

    @app.post("/api/execution/revision/draft")
    async def api_revision_draft_create(request: Request, body: dict = None):
        return await _revision(request, body or {}, "revision.draft.create")

    @app.get("/api/execution/command/{command_id}")
    async def api_execution_command(command_id: str, request: Request):
        """One control command's current state, for confirming it by id.

        A client that submitted a command (a steer, say) reads its status
        here instead of resubmitting it to learn whether it was applied.
        Readable by whoever may read the command's execution.
        """
        from openprogram.runtime.execution import default_store

        store = default_store()
        command = store.get_command(command_id)
        execution = store.get_execution(command.execution_id) if command is not None else None
        actor, bound_session = _actor_and_session(request)
        if execution is None or not _authorize_read(actor, bound_session, execution, "execution.snapshot", request.query_params.get("conversation_session_id")):
            return JSONResponse({"error": "not_found", "command_id": command_id}, status_code=404)
        update = {"type": "execution.command.updated", "command": command.to_dict()}
        return JSONResponse({**update, "data": {"command": update["command"]}})

    @app.post("/api/execution/command/{command_id}/withdraw")
    async def api_execution_command_withdraw(command_id: str, request: Request):
        """Take back a steer that has not reached its turn.

        A steer waits, accepted, for the turn's next safe point; until then
        whoever may steer the execution can withdraw it, and the client
        edits or removes the queued message. ``withdrawn`` is false when a
        safe point already took the message: it is part of the turn.
        """
        from openprogram.runtime.execution import default_store

        store = default_store()
        command = store.get_command(command_id)
        execution = store.get_execution(command.execution_id) if command is not None else None
        actor, bound_session = _actor_and_session(request)
        if execution is None or not _authorize_read(actor, bound_session, execution, "execution.steer", request.query_params.get("conversation_session_id")):
            return JSONResponse({"error": "not_found", "command_id": command_id}, status_code=404)
        command, withdrawn = store.withdraw_steer(command_id)
        if command is None:
            return JSONResponse({"error": "not_found", "command_id": command_id}, status_code=404)
        update = {"type": "execution.command.updated", "command": command.to_dict(), "withdrawn": withdrawn}
        return JSONResponse({**update, "data": {"command": update["command"], "withdrawn": withdrawn}})

    @app.get("/api/execution/{execution_id}/revision/draft/{draft_id}")
    async def api_revision_draft_get(execution_id: str, draft_id: str, request: Request):
        return await _revision(request, {
            "type": "revision.draft", "action": "revision.draft.get",
            "execution_id": execution_id, "draft_id": draft_id,
        }, "revision.draft.get")

    for action, path, method in (
        ("revision.draft.replace", "replace", "put"),
        ("revision.draft.discard", "discard", "post"),
        ("revision.validate", "validate", "post"),
        ("revision.approve", "approve", "post"),
        ("revision.publish", "publish", "post"),
    ):
        async def revision_endpoint(
            request: Request, draft_id: str, body: dict = None, _action=action
        ):
            payload = body or {}
            if payload.get("draft_id") != draft_id:
                return JSONResponse({"error": "invalid_command"}, status_code=400)
            return await _revision(request, payload, _action)

        revision_endpoint.__name__ = "api_" + action.replace(".", "_")
        getattr(app, method)(f"/api/execution/revision/draft/{{draft_id}}/{path}")(
            revision_endpoint
        )

    @app.get("/api/execution/{execution_id}/debugger")
    async def api_execution_debugger_state(execution_id: str, request: Request):
        """Return the canonical inspection state for one execution.

        The debugger needs the immutable checkpoint history, unresolved
        execution-owned waits, and revision draft state together with the
        ordinary execution snapshot.  This read is authorized against the
        same execution boundary as snapshot/events and never accepts client
        supplied project or session identifiers.
        """
        from openprogram.runtime.execution import default_store
        from openprogram.runtime.execution.recovery.checkpoints import ExecutionCheckpointStore
        from openprogram.runtime.execution.recovery.effects import EffectStore
        from openprogram.runtime.execution.revision_public import project_draft_state
        from openprogram.runtime.execution.revisions import RevisionControlService
        from openprogram.runtime.execution.waits import DurableWaitStore

        store = default_store()
        execution = store.get_execution(execution_id)
        actor, bound_session = _actor_and_session(request)
        if execution is None or not _authorize_read(
            actor, bound_session, execution, "execution.snapshot",
            request.query_params.get("conversation_session_id"),
        ):
            return JSONResponse(
                {"error": "not_found", "execution_id": execution_id},
                status_code=404,
            )
        checkpoints = ExecutionCheckpointStore(store).list_for_execution(execution_id)
        revision_service = RevisionControlService(store)
        drafts = [
            project_draft_state(revision_service, draft.draft_id)
            for draft in revision_service.list_drafts_for_execution(execution_id)
        ]
        unresolved_effects = []
        for effect in EffectStore(store).list_unresolved(execution_id):
            # Effect metadata may include full provider context or tool
            # arguments. Only project the registered operation and lifecycle.
            kind = effect.metadata.get("kind")
            payload = effect.metadata.get("payload")
            tool_name = payload.get("tool_name") if isinstance(payload, dict) else None
            unresolved_effects.append({
                "effect_id": effect.effect_id, "status": effect.status.value,
                "classification": effect.classification.value,
                "kind": kind if kind in {"provider.before", "tool.before"} else None,
                "tool_name": tool_name if kind == "tool.before" and isinstance(tool_name, str) else None,
                "created_at": effect.created_at, "updated_at": effect.updated_at,
                "dispatched_at": effect.dispatched_at,
            })
        return JSONResponse({
            "type": "execution.debugger.state",
            "execution_id": execution_id,
            "checkpoints": [checkpoint.to_dict() for checkpoint in checkpoints],
            "waits": [wait.to_dict() for wait in DurableWaitStore(store).list_open(execution_id=execution_id)],
            "drafts": drafts,
            "unresolved_effects": unresolved_effects,
        })

    # Plain functions, like the list above: the snapshot reads job records
    # under the conversation's lock, in FastAPI's thread pool.
    @app.get("/api/execution/{execution_id}")
    def api_execution_snapshot(execution_id: str, request: Request):
        from openprogram.runtime.execution import default_store

        execution = default_store().get_execution(execution_id)
        actor, bound_session = _actor_and_session(request)
        if execution is None or not _authorize_read(actor, bound_session, execution, "execution.snapshot", request.query_params.get("conversation_session_id")):
            return JSONResponse({"error": "not_found", "execution_id": execution_id}, status_code=404)
        snapshot = _execution_payload(execution)
        return JSONResponse({"type": "execution.snapshot", "snapshot": snapshot, "data": snapshot})

    @app.get("/api/execution/{execution_id}/events")
    def api_execution_events(execution_id: str, request: Request, after_sequence: int = 0):
        from openprogram.runtime.execution import default_store

        execution = default_store().get_execution(execution_id)
        actor, bound_session = _actor_and_session(request)
        if execution is None or not _authorize_read(actor, bound_session, execution, "execution.events", request.query_params.get("conversation_session_id")):
            return JSONResponse({"error": "not_found", "execution_id": execution_id}, status_code=404)
        try:
            replay = default_store().read_event_replay(
                execution_id, after_sequence=after_sequence,
            )
        except Exception:
            return JSONResponse({"error": "not_found", "execution_id": execution_id}, status_code=404)
        snapshot = _execution_payload(replay.execution, event_sequence=replay.cursor.next_sequence - 1)
        return JSONResponse({
            "execution_id": execution_id,
            "events": [_public_event(event) for event in replay.events],
            "event_cursor": replay.cursor.to_dict(),
            "recovery": replay.recovery,
            "snapshot": snapshot,
        })

    @app.get("/api/execution/{execution_id}/audit")
    async def api_execution_audit(execution_id: str, request: Request):
        from openprogram.runtime.execution import default_store

        store = default_store()
        execution = store.get_execution(execution_id)
        actor, bound_session = _actor_and_session(request)
        if execution is None or not _authorize_read(actor, bound_session, execution, "audit.read", request.query_params.get("conversation_session_id")):
            return JSONResponse({"error": "not_found", "execution_id": execution_id}, status_code=404)
        try:
            store.append_audit_event(
                execution_id=execution_id, actor=actor or {}, action="audit.read",
                result="allowed", surface="rest", payload={"purpose": "view"},
            )
            events = store.list_audit_events(execution_id, actor=actor or {},
                                            conversation_session_id=request.query_params.get("conversation_session_id"))
        except Exception:
            return JSONResponse({"error": "not_found", "execution_id": execution_id}, status_code=404)
        return JSONResponse({"execution_id": execution_id, "events": [event.to_dict() for event in events]})

    @app.get("/api/execution/{execution_id}/trajectory")
    async def api_execution_trajectory(
        execution_id: str,
        request: Request,
        format: str = "json",
        include_audit: bool = False,
    ):
        from openprogram.runtime.execution import default_store
        from openprogram.runtime.execution.trajectory import export_execution_trajectory

        fmt = (format or "json").strip().lower()
        if fmt not in {"json", "jsonl", "openai_eval"}:
            return JSONResponse({"error": "invalid format; expected json, jsonl, or openai_eval"}, status_code=400)

        store = default_store()
        execution = await asyncio.to_thread(store.get_execution, execution_id)
        actor, bound_session = _actor_and_session(request)
        conv_sid = request.query_params.get("conversation_session_id")
        if execution is None or not _authorize_read(actor, bound_session, execution, "execution.events", conv_sid):
            return JSONResponse({"error": "not_found", "execution_id": execution_id}, status_code=404)
        if include_audit and not _authorize_read(actor, bound_session, execution, "audit.read", conv_sid):
            return JSONResponse({"error": "not_found", "execution_id": execution_id}, status_code=404)

        bundle = await asyncio.to_thread(
            export_execution_trajectory,
            store,
            execution_id,
            include_audit=bool(include_audit),
        )
        if fmt == "jsonl":
            return PlainTextResponse(bundle.to_jsonl(), media_type="application/x-ndjson")
        if fmt == "openai_eval":
            return JSONResponse({"execution_id": execution_id, "messages": bundle.to_openai_eval_messages()})
        return JSONResponse(bundle.to_dict())

    @app.post("/api/execution/{execution_id}/counterfactual", openapi_extra=_openapi_body(CounterfactualReplayRequest))
    async def api_execution_counterfactual(execution_id: str, request: Request):
        import json as _json
        from openprogram.runtime.execution import default_store
        from openprogram.runtime.execution.counterfactual import (
            CounterfactualOverride,
            CounterfactualReplayEngine,
        )
        from openprogram.runtime.execution.trajectory import export_execution_trajectory

        raw = await request.body()
        try:
            body = _json.loads(raw) if raw and raw.strip() else {}
        except ValueError as exc:
            return JSONResponse({"error": f"invalid JSON: {exc}"}, status_code=400)
        if not isinstance(body, dict):
            return JSONResponse({"error": "body must be a JSON object"}, status_code=400)

        raw_fork = body.get("fork_at_step", 0)
        if isinstance(raw_fork, bool):
            return JSONResponse({"error": "fork_at_step must be a non-negative integer"}, status_code=400)
        try:
            fork_at_step = int(raw_fork if raw_fork is not None else 0)
        except (TypeError, ValueError):
            return JSONResponse({"error": "fork_at_step must be a non-negative integer"}, status_code=400)
        if fork_at_step < 0:
            return JSONResponse({"error": "fork_at_step must be >= 0"}, status_code=400)

        override_model = body.get("override_model")
        if override_model is not None and not isinstance(override_model, str):
            return JSONResponse({"error": "override_model must be a string"}, status_code=400)
        override_prompt = body.get("override_prompt")
        if override_prompt is not None and not isinstance(override_prompt, str):
            return JSONResponse({"error": "override_prompt must be a string"}, status_code=400)
        raw_results = body.get("override_tool_results")
        if raw_results is not None and not isinstance(raw_results, dict):
            return JSONResponse({"error": "override_tool_results must be a JSON object"}, status_code=400)
        override_tool_results: dict[int | str, Any] = {}
        for k, v in (raw_results or {}).items():
            if isinstance(k, bool):
                return JSONResponse({"error": "override_tool_results keys must be step indices or tool names"}, status_code=400)
            if isinstance(k, int):
                if k < 0:
                    return JSONResponse({"error": "override_tool_results step indices must be >= 0"}, status_code=400)
                override_tool_results[k] = v
                continue
            if not isinstance(k, str) or not k.strip():
                return JSONResponse({"error": "override_tool_results keys must be non-empty strings or ints"}, status_code=400)
            stripped_k = k.strip()
            if stripped_k.startswith("-") and stripped_k[1:].isdigit():
                return JSONResponse({"error": "override_tool_results step indices must be >= 0"}, status_code=400)
            override_tool_results[int(stripped_k) if stripped_k.isdigit() else stripped_k] = v
        raw_params = body.get("override_params")
        if raw_params is not None and not isinstance(raw_params, dict):
            return JSONResponse({"error": "override_params must be a JSON object"}, status_code=400)

        store = default_store()
        execution = await asyncio.to_thread(store.get_execution, execution_id)
        actor, bound_session = _actor_and_session(request)
        conv_sid = request.query_params.get("conversation_session_id")
        if execution is None or not _authorize_read(actor, bound_session, execution, "execution.events", conv_sid):
            return JSONResponse({"error": "not_found", "execution_id": execution_id}, status_code=404)

        baseline = await asyncio.to_thread(
            export_execution_trajectory,
            store,
            execution_id,
            include_audit=False,
        )
        override = CounterfactualOverride(
            fork_at_step=fork_at_step,
            override_model=override_model,
            override_prompt=override_prompt,
            override_tool_results=override_tool_results,
            override_params=dict(raw_params or {}),
        )
        cf_bundle, diff = await CounterfactualReplayEngine().replay(baseline, override)
        return JSONResponse({
            "bundle": cf_bundle.to_dict(),
            "diff": asdict(diff),
        })

    @app.post("/api/execution/{execution_id}/signal", openapi_extra=_openapi_body(WorkflowSignalRequest))
    async def api_execution_signal(execution_id: str, request: Request):
        import json as _json
        from openprogram.runtime.execution import default_store
        from openprogram.runtime.execution.recovery.effects import EffectStore
        from openprogram.runtime.execution.run_control.records import _TERMINAL_STATUSES
        from openprogram.runtime.execution.workflows import DurableWorkflowRuntime

        raw = await request.body()
        try:
            body = _json.loads(raw) if raw and raw.strip() else {}
        except ValueError as exc:
            return JSONResponse({"error": f"invalid JSON: {exc}"}, status_code=400)
        if not isinstance(body, dict):
            return JSONResponse({"error": "body must be a JSON object"}, status_code=400)

        signal_key = str(body.get("signal_key") or "").strip()
        if not signal_key:
            return JSONResponse({"error": "signal_key is required"}, status_code=400)

        store = default_store()
        execution = await asyncio.to_thread(store.get_execution, execution_id)
        actor, bound_session = _actor_and_session(request)
        conv_sid = request.query_params.get("conversation_session_id")
        if execution is None or not _authorize_read(actor, bound_session, execution, "execution.steer", conv_sid):
            return JSONResponse({"error": "not_found", "execution_id": execution_id}, status_code=404)

        status_value = str(getattr(getattr(execution, "status", None), "value", getattr(execution, "status", "")) or "")
        if status_value in _TERMINAL_STATUSES:
            return JSONResponse(
                {"error": "execution already terminal", "status": status_value},
                status_code=409,
            )

        attempt_id = execution.current_attempt_id
        if not attempt_id and hasattr(store, "list_attempts"):
            attempts = await asyncio.to_thread(store.list_attempts, execution_id)
            attempt_id = attempts[-1].attempt_id if attempts else None
        if not attempt_id:
            return JSONResponse({"error": "execution has no active or prior attempt"}, status_code=409)

        workflow = DurableWorkflowRuntime(
            EffectStore(store),
            execution_id=execution_id,
            attempt_id=attempt_id,
        )

        def _record_signal():
            delivered = workflow.deliver_signal(signal_key, payload=body.get("payload"))
            store.append_audit_event(
                execution_id=execution_id,
                actor=actor or {},
                action="execution.signal",
                result="delivered",
                surface="rest",
                payload={"signal_key": signal_key, "effect_id": delivered.effect_id},
            )
            return delivered

        effect = await asyncio.to_thread(_record_signal)
        from openprogram.runtime.execution.workflow_engine import get_workflow_engine

        resume_state = get_workflow_engine().notify_signal(execution_id, signal_key)
        emit_ws_frame({
            "type": "execution_signal_delivered",
            "execution_id": execution_id,
            "session_id": execution.session_id,
            "signal_key": signal_key,
            "effect_id": effect.effect_id,
            "workflow_resume": resume_state,
        })
        return JSONResponse({
            "ok": True,
            "execution_id": execution_id,
            "signal_key": signal_key,
            "effect_id": effect.effect_id,
            "workflow_resume": resume_state,
        })

    async def _handle_fork_live(execution_id: str, request: Request):
        import json as _json
        from openprogram.interfaces.server.rbac import authorize_route_actor
        from openprogram.runtime.execution import default_store
        from openprogram.runtime.execution.counterfactual import fork_execution_live

        actor, _, err_code = authorize_route_actor(request, "executions:write")
        if err_code:
            return JSONResponse(
                {"error": "unauthorized" if err_code == 401 else "forbidden"},
                status_code=err_code,
            )

        raw = await request.body()
        try:
            body = _json.loads(raw) if raw and raw.strip() else {}
        except ValueError as exc:
            return JSONResponse({"error": f"invalid JSON: {exc}"}, status_code=400)
        if not isinstance(body, dict):
            return JSONResponse({"error": "body must be a JSON object"}, status_code=400)
        try:
            req_model = LiveForkRequest.model_validate(body)
        except Exception as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        if req_model.fork_at_step < 0:
            return JSONResponse({"error": "fork_at_step must be >= 0"}, status_code=400)

        store = default_store()
        execution = await asyncio.to_thread(store.get_execution, execution_id)
        if execution is None:
            return JSONResponse({"error": "not_found", "execution_id": execution_id}, status_code=404)
        _, bound_session = _actor_and_session(request)
        if bound_session is not None and bound_session != execution.session_id:
            return JSONResponse({"error": "forbidden"}, status_code=403)
        from openprogram.state.authority import SCOPED_SPEAKER_KINDS

        if (
            isinstance(actor, dict)
            and actor.get("speaker_kind") in SCOPED_SPEAKER_KINDS
            and "*" not in (actor.get("scopes") or ())
        ):
            from openprogram.runtime.execution.projections.public import project_id_for_session

            bound_ws = actor.get("workspace_id")
            if isinstance(bound_ws, str) and bound_ws:
                exec_ws = project_id_for_session(execution.session_id)
                if exec_ws != bound_ws:
                    return JSONResponse({"error": "forbidden"}, status_code=403)
        elif not _authorize_read(actor, bound_session, execution, "execution.fork"):
            return JSONResponse({"error": "forbidden"}, status_code=403)

        override_tools: dict[str | int, Any] = {}
        for k, v in (req_model.override_tool_results or {}).items():
            ks = str(k).strip()
            override_tools[int(ks) if ks.isdigit() else ks] = v

        eff_snapshot_id = req_model.sandbox_snapshot_id
        forked_sandbox_doc: dict[str, Any] | None = None
        if req_model.sandbox_checkpoint_id:
            from openprogram.operations.sandbox_manager import get_sandbox_manager
            from openprogram.state.authority import SCOPED_SPEAKER_KINDS
            from openprogram.state.sandbox_images import get_sandbox_image_store

            caller_ws: str | None = None
            if (
                isinstance(actor, dict)
                and actor.get("speaker_kind") in SCOPED_SPEAKER_KINDS
                and "*" not in (actor.get("scopes") or ())
            ):
                caller_ws = str(actor.get("workspace_id") or "") or None
            ckpt = await asyncio.to_thread(
                get_sandbox_image_store().get_checkpoint,
                req_model.sandbox_checkpoint_id,
                workspace_id=caller_ws,
            )
            if ckpt is None:
                return JSONResponse(
                    {"error": "sandbox_checkpoint_not_found", "checkpoint_id": req_model.sandbox_checkpoint_id},
                    status_code=404,
                )
            try:
                fork_res = await asyncio.to_thread(
                    get_sandbox_manager().fork_live_sandbox,
                    str(ckpt["sandbox_id"]),
                    checkpoint_id=str(ckpt["checkpoint_id"]),
                    workspace_id=str(ckpt["workspace_id"]),
                )
            except FileNotFoundError:
                return JSONResponse({"error": "sandbox_checkpoint_not_found"}, status_code=404)
            forked_sandbox_doc = fork_res.get("sandbox")
            if not eff_snapshot_id and ckpt.get("fs_snapshot_id"):
                eff_snapshot_id = str(ckpt["fs_snapshot_id"])

        try:
            result = await fork_execution_live(
                execution_id,
                store=store,
                fork_at_step=req_model.fork_at_step,
                override_tool_results=override_tools,
                override_model=req_model.override_model,
                override_prompt=req_model.override_prompt,
                override_params=dict(req_model.override_params or {}),
                mode=req_model.mode,
                actor=actor if isinstance(actor, dict) else None,
                sandbox_snapshot_id=eff_snapshot_id,
            )
        except KeyError:
            if forked_sandbox_doc is not None and forked_sandbox_doc.get("sandbox_id"):
                with contextlib.suppress(Exception):
                    await asyncio.to_thread(
                        get_sandbox_manager().delete_sandbox,
                        str(forked_sandbox_doc["sandbox_id"]),
                        workspace_id=str(forked_sandbox_doc.get("workspace_id") or caller_ws or ""),
                    )
            return JSONResponse({"error": "not_found", "execution_id": execution_id}, status_code=404)
        except ValueError as exc:
            if forked_sandbox_doc is not None and forked_sandbox_doc.get("sandbox_id"):
                with contextlib.suppress(Exception):
                    await asyncio.to_thread(
                        get_sandbox_manager().delete_sandbox,
                        str(forked_sandbox_doc["sandbox_id"]),
                        workspace_id=str(forked_sandbox_doc.get("workspace_id") or caller_ws or ""),
                    )
            return JSONResponse({"error": str(exc)}, status_code=400)
        except Exception:
            if forked_sandbox_doc is not None and forked_sandbox_doc.get("sandbox_id"):
                with contextlib.suppress(Exception):
                    await asyncio.to_thread(
                        get_sandbox_manager().delete_sandbox,
                        str(forked_sandbox_doc["sandbox_id"]),
                        workspace_id=str(forked_sandbox_doc.get("workspace_id") or caller_ws or ""),
                    )
            raise
        if forked_sandbox_doc is not None:
            result = {**result, "forked_sandbox": forked_sandbox_doc}

        def _audit_fork():
            store.append_audit_event(
                execution_id=execution_id,
                actor=actor or {},
                action="execution.fork_live",
                result="created",
                surface="rest",
                payload={
                    "branch_execution_id": result["branch_execution_id"],
                    "fork_at_step": req_model.fork_at_step,
                    "mode": req_model.mode,
                },
            )

        await asyncio.to_thread(_audit_fork)
        return JSONResponse({"ok": True, **result})

    @app.post("/api/execution/{execution_id}/fork-live", openapi_extra=_openapi_body(LiveForkRequest))
    async def api_execution_fork_live(execution_id: str, request: Request):
        return await _handle_fork_live(execution_id, request)

    @app.post("/api/executions/{execution_id}/fork-live", openapi_extra=_openapi_body(LiveForkRequest))
    async def api_executions_fork_live_alias(execution_id: str, request: Request):
        return await _handle_fork_live(execution_id, request)
