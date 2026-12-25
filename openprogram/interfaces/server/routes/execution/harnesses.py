"""The outside agents (Codex) a conversation can run in, and a branch's choice of one.

``GET /api/harnesses`` lists them as this computer has them; a conversation
on another machine asks that machine through the ``list_harnesses``
WebSocket action, which is forwarded like any action naming its
conversation. ``POST /api/sessions/{id}/harness`` switches a branch's engine
(to the ``model`` the pane read from the conversation's machine, else this
computer's default) and ``POST /api/sessions/{id}/harness_agent`` its agent
choice; both write the branch the pane shows (``branch_id``), like the
other run settings. ``GET``, ``POST``, ``PUT`` and ``DELETE /api/harnesses/acp-agents``
list, add, change and remove the ACP agents the person names by their command
(``runtime/harnesses/acp/agents.py``). ``POST /api/harnesses/{id}/check`` asks an agent
whether it is signed in and which models it has; ``GET /api/harnesses/{id}/sessions`` lists the
conversations an ACP agent keeps itself, and ``POST /api/harnesses/{id}/sessions/import`` brings
them in (``runtime/harnesses/acp/history.py``).
"""
from __future__ import annotations

import asyncio
import contextlib

from fastapi import Request
from fastapi.responses import JSONResponse

from openprogram.interfaces.server.websocket_actions import harnesses as harness_actions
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
    if entry.get("error") in ("this_computer_only", "unreachable"):
        return entry["error"]
    if not entry.get("installed"):
        return "not_installed"
    # An ACP agent can be picked signed out: the chat then says which command signs in.
    if not entry.get("signedIn") and "signIn" not in entry:
        return "not_signed_in"
    if not entry.get("models"):
        return "no_models"
    return None


def switch_harness(session_id: str, body: dict) -> tuple[int, dict]:
    from openprogram.interfaces.server import server as _s
    from openprogram.interfaces.server.branch_settings import write_branch_settings
    from openprogram.interfaces.server.routes.execution.runtime import picked_reply
    from openprogram.runtime.harnesses import provider_of
    from openprogram.runtime.harnesses.models import read_harness
    from openprogram.state.store.session.branch_config import BranchConfigConflict

    harness = str(body.get("harness") or "").strip()
    if harness != OPENPROGRAM and provider_of(harness) is None:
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
        from openprogram.runtime.harnesses.machine import MachineAgentError, of_session
        try:
            machine = of_session(session_id)
        except MachineAgentError as exc:
            return 409, {"error": "harness_unavailable", "code": "unreachable", "message": str(exc)}
        entry = read_harness(harness, machine=machine)
        why = _unavailable(entry)
        if why:
            # What to run there comes with it, for a client with no dialog of its own.
            return 409, {"error": "harness_unavailable", "code": why,
                         **({"setup": entry["setup"]} if entry.get("setup") else {})}
        if "signIn" in entry and (current.get("harness") or OPENPROGRAM) != harness:
            from openprogram.runtime.harnesses.acp.client import check_later
            check_later(harness, machine)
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
    from openprogram.runtime.harnesses.acp.agents import entered_command
    from openprogram.runtime.harnesses.acp.client import binary_path
    return {"id": agent.id, "name": agent.label, "command": [agent.command, *agent.args],
            "command_text": entered_command(agent),
            "env": [name for name, _ in agent.env] + list(agent.missing_env), "missing_env": list(agent.missing_env),
            "installed": binary_path(agent) is not None}


def added_agents() -> dict:
    from openprogram.runtime.harnesses.acp.agents import custom_agents
    return {"agents": [_added_agent(agent) for agent in custom_agents().values()]}


def add_agent(body: dict) -> tuple[int, dict]:
    from openprogram.runtime.harnesses.acp.agents import AcpAgentError, add
    try:
        agent = add(body.get("name"), body.get("command"), body.get("env"))
    except AcpAgentError as exc:
        return 400, {"error": exc.code, "code": exc.code}
    return 200, _changed(agent)


def _changed(agent) -> dict:
    from openprogram.runtime.harnesses.acp.client import check_later
    emit_ws_frame({"type": "agent_settings_changed", "data": {}})
    check_later(agent.id)  # its sign-in and models, before the first message
    return _added_agent(agent)


def update_agent(agent_id: str, body: dict) -> tuple[int, dict]:
    from openprogram.runtime.harnesses.acp.agents import AcpAgentError, update
    try:
        agent = update(agent_id, body.get("name"), body.get("command"), body.get("env"))
    except AcpAgentError as exc:
        return 400, {"error": exc.code, "code": exc.code}
    if agent is None:
        return 404, {"error": "unknown_harness", "code": "unknown_harness"}
    return 200, _changed(agent)


def remove_agent(agent_id: str) -> tuple[int, dict]:
    from openprogram.runtime.harnesses.acp.agents import remove
    if not remove(agent_id):
        return 404, {"error": "unknown_harness"}
    emit_ws_frame({"type": "agent_settings_changed", "data": {}})
    return 200, {"ok": True}


#: The answer to an agent whose conversations cannot be read, by ``HistoryError.code``.
_HISTORY_STATUS = {"unknown_harness": 404, "not_installed": 409, "not_supported": 409, "not_signed_in": 409}


def agent_sessions(harness: str) -> tuple[int, dict]:
    from openprogram.runtime.harnesses.acp.history import HistoryError, list_sessions
    try:
        return 200, {"candidates": list_sessions(harness)}
    except HistoryError as exc:
        return _HISTORY_STATUS.get(exc.code, 502), {"error": str(exc), "code": exc.code}


def import_agent_sessions(harness: str, body: dict) -> tuple[int, dict]:
    from openprogram.runtime.harnesses.acp.history import HistoryError, import_sessions
    ids = body.get("ids")
    if ids is not None and not (isinstance(ids, list) and all(isinstance(one, str) for one in ids)):
        return 400, {"error": "ids must be a list of session ids", "code": "bad_ids"}
    try:
        results = import_sessions(harness, ids)
    except HistoryError as exc:
        return _HISTORY_STATUS.get(exc.code, 502), {"error": str(exc), "code": exc.code}
    changed = [row["session_id"] for row in results if row["status"] in ("created", "appended") or row.get("moved")]
    if changed:
        from openprogram.interfaces.server.websocket_actions.session import broadcast_sessions_changed
        broadcast_sessions_changed(changed)
        # An import can register the folders its conversations ran in.
        emit_ws_frame({"type": "projects_changed", "data": {}})
    return 200, {"results": results}


def register(app):
    @app.get("/api/harnesses")
    async def list_harnesses(request: Request, refresh: bool = False, session_id: str = "", project_id: str = "",
                             harness: str = ""):
        from openprogram.interfaces.server.rbac import require_route_scope

        _, _, auth_err = require_route_scope(request, "chat:read")
        if auth_err is not None:
            return auth_err
        asked = {"refresh": refresh, "session_id": session_id, "project_id": project_id, "harness": harness}
        return JSONResponse(content=await asyncio.to_thread(harness_actions._list, asked))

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

    @app.put("/api/harnesses/acp-agents/{agent_id}")
    async def update_acp_agent(agent_id: str, request: Request, body: dict | None = None):
        from openprogram.interfaces.server.rbac import require_owner_route

        _, auth_err = require_owner_route(request, "system:reload")
        if auth_err is not None:
            return auth_err
        status, payload = await asyncio.to_thread(update_agent, agent_id, body or {})
        return JSONResponse(content=payload, status_code=status)

    @app.post("/api/harnesses/{harness}/check")
    async def check_harness(harness: str, request: Request, session_id: str = "", project_id: str = ""):
        from openprogram.interfaces.server.rbac import require_owner_route

        _, auth_err = require_owner_route(request, "system:reload")
        if auth_err is not None:
            return auth_err
        entry = await asyncio.to_thread(
            harness_actions._check, {"harness": harness, "session_id": session_id, "project_id": project_id})
        if not entry:
            return JSONResponse({"error": "unknown_harness", "code": "unknown_harness"}, status_code=404)
        return JSONResponse(content={"harness": entry})

    @app.get("/api/harnesses/{harness}/sessions")
    async def list_agent_sessions(harness: str, request: Request):
        from openprogram.interfaces.server.rbac import require_owner_route

        _, auth_err = require_owner_route(request, "system:reload")
        if auth_err is not None:
            return auth_err
        status, payload = await asyncio.to_thread(agent_sessions, harness)
        return JSONResponse(content=payload, status_code=status)

    @app.post("/api/harnesses/{harness}/sessions/import")
    async def import_agent_sessions_route(harness: str, request: Request, body: dict | None = None):
        from openprogram.interfaces.server.rbac import require_owner_route

        _, auth_err = require_owner_route(request, "system:reload")
        if auth_err is not None:
            return auth_err
        status, payload = await asyncio.to_thread(import_agent_sessions, harness, body or {})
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

        _, auth_err = await asyncio.to_thread(authorize_session_request, request, session_id, "chat:write")
        if auth_err is not None:
            return auth_err
        status, payload = await asyncio.to_thread(switch_harness, session_id, body or {})
        return JSONResponse(content=payload, status_code=status)

    @app.post("/api/sessions/{session_id}/harness_agent")
    async def set_harness_agent(session_id: str, request: Request, body: dict | None = None):
        from openprogram.interfaces.server.rbac import authorize_session_request

        _, auth_err = await asyncio.to_thread(authorize_session_request, request, session_id, "chat:write")
        if auth_err is not None:
            return auth_err
        status, payload = await asyncio.to_thread(choose_agent, session_id, body or {})
        return JSONResponse(content=payload, status_code=status)
