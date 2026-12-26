"""Owner-authenticated Goal projection and mutation endpoints."""
from __future__ import annotations

import asyncio

from fastapi import Request
from fastapi.responses import JSONResponse

from openprogram.host import runtime_facts
from openprogram.host._platform.language import said
from openprogram.interfaces.server.rbac import authorize_session_request


def goal_turn_actor(actor: dict, session_id: str | None) -> dict | None:
    """Bind a Goal turn to the authenticated caller, never to client-supplied fields."""
    from openprogram.runtime.permissions.authority import restricted_mesh_peer_authority
    from openprogram.state.authority import extract_tenant_context, is_scoped_principal, normalize_authority

    identity = normalize_authority(actor)
    if not identity:
        return None
    peer = restricted_mesh_peer_authority()
    if not is_scoped_principal(actor) and peer is None:
        return identity
    if not isinstance(session_id, str) or not session_id.strip():
        return None
    if peer is not None:
        return None if is_scoped_principal(actor) else {**peer, "session_ids": [session_id]}
    # TurnRequest enforces the host capability tier. It cannot restrict an
    # owner's file/process access to a tenant, even with a session binding.
    if identity["authority_tier"] != "paired":
        return None
    snapshot = {**identity, **extract_tenant_context(actor), "session_ids": [session_id]}
    if actor.get("workspace_ids") is not None:
        workspaces = actor["workspace_ids"]
        if not isinstance(workspaces, (list, tuple, set, frozenset)) or not all(isinstance(w, str) for w in workspaces):
            return None
        snapshot["workspace_ids"] = sorted(workspaces)
    return snapshot


def goal_limits(values: dict) -> dict:
    """Validate the entire JSON limit set before either creation or a budget change."""
    from openprogram.programs.tools.planning.goal import positive_float, positive_int
    from openprogram.programs.tools.planning.goal.command import BUDGET_KEYS

    if values.keys() - set(BUDGET_KEYS):
        raise ValueError("Unknown Goal argument")
    limits = {}
    for key, value in values.items():
        if key == "max_tokens":
            if type(value) is not int:
                raise ValueError("max_tokens must be an integer")
            limits[key] = positive_int(value, name=key)
        else:
            if type(value) not in (int, float):
                raise ValueError(f"{key} must be a number")
            limits[key] = positive_float(value, name=key)
    return limits


def register(app):
    # The class itself lives with the usage ledger's Goal port: importing it
    # from the Goal tool would load every Program before the port binds.
    from openprogram.models.usage.goal_port import GoalStateUnavailable

    @app.exception_handler(GoalStateUnavailable)
    async def goal_state_unavailable(_request, _error):
        return JSONResponse(content={"error": "GoalStateUnavailable"}, status_code=503)

    # Plain functions: FastAPI runs them in its thread pool, so a Goal read
    # or change under the conversation's lock never holds the event loop.
    @app.get("/api/sessions/{session_id}/goal")
    def get_goal(session_id: str, request: Request, recover: bool = True):
        _, auth_err = authorize_session_request(request, session_id, "chat:read")
        if auth_err is not None:
            return auth_err
        runtime_facts.load_programs()
        import openprogram.programs.tools.planning.goal as goal_module
        goal = goal_module.load_goal(session_id)
        if not goal:
            return JSONResponse(content={"error": "GoalNotFound"}, status_code=404)
        # Reading a version before a pause or cancellation must not launch work.
        if recover:
            from openprogram.programs.tools.planning.goal import chat
            if not chat.recover_unsettled(session_id, goal):
                chat.continue_after_failure(session_id, goal)
        return JSONResponse(content=goal_module.goal_projection(goal, session_id))

    @app.post("/api/sessions/{session_id}/goal/queue")
    async def goal_queue(session_id: str, request: Request, body: dict = None):
        """The client's send queue holds a message for this conversation's next turn."""
        _, auth_err = await asyncio.to_thread(authorize_session_request, request, session_id, "chat:write")
        if auth_err is not None:
            return auth_err
        from openprogram.programs.tools.planning.goal import chat
        chat.note_user_waiting(session_id, bool((body or {}).get("waiting")))
        return JSONResponse(content={"ok": True})

    @app.post("/api/sessions/{session_id}/goal")
    def mutate_goal(session_id: str, request: Request, body: dict = None):
        actor, auth_err = authorize_session_request(request, session_id, "chat:write")
        if auth_err is not None:
            return auth_err
        import openprogram.programs.tools.planning.goal as goal_module
        payload = body or {}
        action = str(payload.get("action") or "").strip()
        if action == "resume":
            trusted = goal_turn_actor(actor, session_id)
            if trusted is None:
                return JSONResponse(content={"error": "forbidden"}, status_code=403)
            goal = goal_module.load_goal(session_id)
            if not goal or goal.get("status") not in goal_module.RESUMABLE_STATUSES:
                return JSONResponse(content={"error": "GoalNotResumable"}, status_code=409)
            try:
                goal_module.check_goal_preconditions(goal, payload.get("expected"))
                from openprogram.programs.tools.planning.goal import chat
                goal = chat.resume(session_id, payload.get("expected"))
                execution = chat.start_from_controls(session_id, trusted_actor=trusted, expected=chat.identity(goal))
            except ValueError as exc:
                return JSONResponse(content={"error": said(exc)}, status_code=409)
            response = goal_module.goal_projection(goal_module.load_goal(session_id), session_id)
            response["admission"] = execution
            return JSONResponse(content=response)
        values = {key: value for key, value in payload.items() if key not in {"action", "expected"}}
        if action.lower() == "budget":
            try:
                values = goal_limits(values)
                if not values:
                    raise ValueError("Specify at least one Goal limit")
            except (ValueError, OverflowError) as exc:
                return JSONResponse(content={"error": said(exc)}, status_code=400)
        try:
            goal = goal_module.apply_goal_action(session_id, action, expected=payload.get("expected"), **values)
        except goal_module.GoalStopUnconfirmed as exc:
            return JSONResponse(content={**goal_module.goal_projection(exc.goal, session_id), "stop_error": str(exc)})
        except ValueError as exc:
            return JSONResponse(content={"error": said(exc)}, status_code=409)
        return JSONResponse(content=goal_module.goal_projection(goal, session_id))
