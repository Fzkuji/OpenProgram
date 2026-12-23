"""The outside agents (Codex) a conversation can run in, and a branch's choice of one.

``GET /api/harnesses`` lists them as this computer has them; a conversation
on another machine asks that machine through the ``list_harnesses``
WebSocket action, which is forwarded like any action naming its
conversation. ``POST /api/sessions/{id}/harness`` switches a branch's engine
(to the ``model`` the pane read from the conversation's machine, else this
computer's default) and ``POST /api/sessions/{id}/harness_agent`` its agent
choice; both write the branch the pane shows (``branch_id``), like the
other run settings. ``GET``, ``POST`` and ``DELETE /api/harnesses/acp-agents``
list, add and remove the ACP agents the person names by their command
(``runtime/harnesses/acp/agents.py``).
"""
from __future__ import annotations

import asyncio
import contextlib

from fastapi import Request
from fastapi.responses import JSONResponse

from openprogram.runtime.events import emit_ws_frame

#: OpenProgram's own engine; the stored setting is ``None`` for it.
OPENPROGRAM = "openprogram"
#: The settings a switch to a harness replaces and a switch back restores.
RETURN_FIELDS = ("provider_override", "model_override", "thinking_effort")


def _branch_config(session_id: str, body: dict) -> dict:
    from openprogram.interfaces.server.branch_settings import branch_target
    from openprogram.runtime.context.session_database import default_db
    from openprogram.state.store.session.branch_config import config_for_branch
    row = default_db().get_session(session_id) or {}
    named = branch_target(body)["branch_id"]
    return config_for_branch(row, named or row.get("active_branch_id"))


def harness_values(current: dict, harness: str, entry: dict | None) -> dict:
    """The branch settings a switch to ``harness`` writes.

    A switch to a harness takes its default model and effort and its
    default agent, keeping the branch's OpenProgram model and effort in
    ``harness_return``; a switch back to OpenProgram puts those back.
    """
    from openprogram.runtime.harnesses import provider_of
    was = current.get("harness") or OPENPROGRAM
    kept = current.get("harness_return") if was != OPENPROGRAM else {key: current.get(key) for key in RETURN_FIELDS}
    kept = kept if isinstance(kept, dict) else {}
    if harness == OPENPROGRAM:
        return {"harness": None, "harness_agent": None, "harness_return": None,
                **{key: kept.get(key) for key in RETURN_FIELDS}}
    models = (entry or {}).get("models") or []
    model = next((m for m in models if m.get("default")), models[0] if models else None)
    return {"harness": harness, "harness_agent": None, "harness_return": kept,
            "provider_override": provider_of(harness), "model_override": (model or {}).get("id"),
            "thinking_effort": None}


def _unavailable(entry: dict) -> str | None:
    if not entry.get("installed"):
        return "not_installed"
    if not entry.get("signedIn"):
        return "not_signed_in"
    if not entry.get("models"):
        return "no_models"
    return None


def switch_harness(session_id: str, body: dict) -> tuple[int, dict]:
    from openprogram.interfaces.server import server as _s
    from openprogram.interfaces.server.branch_settings import write_branch_settings
    from openprogram.interfaces.server.routes.execution.runtime import picked_reply
    from openprogram.runtime.harnesses import HARNESS_IDS
    from openprogram.runtime.harnesses.models import read_harness
    from openprogram.state.store.session.branch_config import BranchConfigConflict

    harness = str(body.get("harness") or "").strip()
    if harness not in (OPENPROGRAM, *HARNESS_IDS.values()):
        return 400, {"error": "unknown_harness"}
    try:
        current = _branch_config(session_id, body)
    except BranchConfigConflict as exc:
        return 409, {"error": "branch_config_conflict", "code": exc.code}
    entry = None
    model = body.get("model")
    if harness != OPENPROGRAM and isinstance(model, str) and model.strip():
        # The pane read the harness on the conversation's machine and names its default model.
        entry = {"models": [{"id": model.strip(), "default": True}]}
    elif harness != OPENPROGRAM:
        entry = read_harness(harness)
        why = _unavailable(entry)
        if why:
            return 409, {"error": "harness_unavailable", "code": why}
    if (current.get("harness") or OPENPROGRAM) == harness:
        return 200, {"session_id": session_id, "unchanged": True}
    try:
        row, selected = write_branch_settings(session_id, body, harness_values(current, harness, entry))
    except BranchConfigConflict as exc:
        return 409, {"error": "branch_config_conflict", "code": exc.code}
    if selected:
        # The next turn builds the runtime of the model the branch now has.
        with _s._sessions_lock:
            conv = _s._sessions.get(session_id)
            old = conv.pop("runtime", None) if conv is not None else None
        if old is not None and hasattr(old, "close"):
            with contextlib.suppress(Exception):
                old.close()
    emit_ws_frame({"type": "agent_settings_changed", "data": {}})
    if selected:
        # The sidebar marks the conversations an outside agent runs.
        from openprogram.interfaces.server.websocket_actions.session.listing import broadcast_session_upsert
        broadcast_session_upsert(session_id)
    return 200, {"session_id": session_id, **picked_reply(row)}


def choose_agent(session_id: str, body: dict) -> tuple[int, dict]:
    from openprogram.interfaces.server.branch_settings import write_branch_settings
    from openprogram.state.store.session.branch_config import BranchConfigConflict, snapshot
    agent = body.get("agent")
    if not isinstance(agent, str) or not agent.strip():
        return 400, {"error": "missing_agent"}
    agent = agent.strip()
    try:
        row, _selected = write_branch_settings(
            session_id, body, {"harness_agent": None if agent == "default" else agent})
    except BranchConfigConflict as exc:
        return 409, {"error": "branch_config_conflict", "code": exc.code}
    emit_ws_frame({"type": "agent_settings_changed", "data": {}})
    return 200, {"session_id": session_id, "branch_id": row.get("branch_id"),
                 "active_branch_id": row.get("active_branch_id"), "settings": snapshot(row)}


def _added_agent(agent) -> dict:
    """An added agent as the settings page shows it: the names of its environment variables only."""
    from openprogram.runtime.harnesses.acp.client import binary_path
    return {"id": agent.id, "name": agent.label, "command": [agent.command, *agent.args],
            "env": [name for name, _ in agent.env], "installed": binary_path(agent) is not None}


def added_agents() -> dict:
    from openprogram.runtime.harnesses.acp.agents import custom_agents
    return {"agents": [_added_agent(agent) for agent in custom_agents().values()]}


def add_agent(body: dict) -> tuple[int, dict]:
    from openprogram.runtime.harnesses.acp.agents import AcpAgentError, add
    try:
        agent = add(body.get("name"), body.get("command"), body.get("env"))
    except AcpAgentError as exc:
        return 400, {"error": exc.code, "code": exc.code}
    emit_ws_frame({"type": "agent_settings_changed", "data": {}})
    return 200, _added_agent(agent)


def remove_agent(agent_id: str) -> tuple[int, dict]:
    from openprogram.runtime.harnesses.acp.agents import remove
    if not remove(agent_id):
        return 404, {"error": "unknown_harness"}
    emit_ws_frame({"type": "agent_settings_changed", "data": {}})
    return 200, {"ok": True}


def register(app):
    @app.get("/api/harnesses")
    async def list_harnesses(request: Request, refresh: bool = False):
        from openprogram.interfaces.server.rbac import require_route_scope
        from openprogram.runtime.harnesses.models import list_harnesses as read

        _, _, auth_err = require_route_scope(request, "chat:read")
        if auth_err is not None:
            return auth_err
        return JSONResponse(content={"harnesses": await asyncio.to_thread(read, refresh=refresh)})

    @app.get("/api/harnesses/acp-agents")
    async def list_acp_agents(request: Request):
        from openprogram.interfaces.server.rbac import require_owner_route

        _, auth_err = require_owner_route(request, "system:reload")
        if auth_err is not None:
            return auth_err
        return JSONResponse(content=await asyncio.to_thread(added_agents))

    @app.post("/api/harnesses/acp-agents")
    async def add_acp_agent(request: Request, body: dict | None = None):
        from openprogram.interfaces.server.rbac import require_owner_route

        _, auth_err = require_owner_route(request, "system:reload")
        if auth_err is not None:
            return auth_err
        status, payload = await asyncio.to_thread(add_agent, body or {})
        return JSONResponse(content=payload, status_code=status)

    @app.delete("/api/harnesses/acp-agents/{agent_id}")
    async def remove_acp_agent(agent_id: str, request: Request):
        from openprogram.interfaces.server.rbac import require_owner_route

        _, auth_err = require_owner_route(request, "system:reload")
        if auth_err is not None:
            return auth_err
        status, payload = await asyncio.to_thread(remove_agent, agent_id)
        return JSONResponse(content=payload, status_code=status)

    @app.post("/api/harnesses/{harness}/update")
    async def update_harness(harness: str, request: Request):
        from openprogram.interfaces.server.rbac import require_owner_route
        from openprogram.runtime.harnesses.models import update_harness as run

        _, auth_err = require_owner_route(request, "system:reload")
        if auth_err is not None:
            return auth_err
        return JSONResponse(content=await asyncio.to_thread(run, harness))

    @app.post("/api/harnesses/claude-code/sign-in")
    async def sign_in_claude_code(request: Request):
        from openprogram.interfaces.server.owner_auth import require_local_owner_request
        from openprogram.operations.self_update.control.projection import ProjectionAccessError
        from openprogram.runtime.harnesses.claude_code.sign_in import sign_in
        from openprogram.runtime.harnesses.models import read_harness

        try:
            require_local_owner_request(request, exact_origin=True, message="local owner required")
        except ProjectionAccessError:
            return JSONResponse({"code": "local_owner_required"}, status_code=403)

        error = await asyncio.to_thread(sign_in)
        if error:
            return JSONResponse({"code": error}, status_code=409)
        await asyncio.to_thread(read_harness, "claude-code", refresh=True)
        emit_ws_frame({"type": "agent_settings_changed", "data": {}})
        return JSONResponse({"ok": True})

    @app.post("/api/sessions/{session_id}/harness")
    async def set_session_harness(session_id: str, request: Request, body: dict | None = None):
        from openprogram.interfaces.server.rbac import authorize_session_request

        _, auth_err = authorize_session_request(request, session_id, "chat:write")
        if auth_err is not None:
            return auth_err
        status, payload = await asyncio.to_thread(switch_harness, session_id, body or {})
        return JSONResponse(content=payload, status_code=status)

    @app.post("/api/sessions/{session_id}/harness_agent")
    async def set_harness_agent(session_id: str, request: Request, body: dict | None = None):
        from openprogram.interfaces.server.rbac import authorize_session_request

        _, auth_err = authorize_session_request(request, session_id, "chat:write")
        if auth_err is not None:
            return auth_err
        status, payload = await asyncio.to_thread(choose_agent, session_id, body or {})
        return JSONResponse(content=payload, status_code=status)
