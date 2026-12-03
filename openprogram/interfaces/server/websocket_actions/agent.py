"""Agent management WS actions: list / add / delete / set_default."""
from __future__ import annotations

import asyncio
import json


async def handle_list_agents(ws, cmd: dict):
    from openprogram.runtime.agent_registry import manager as _A
    rows = await asyncio.to_thread(lambda: [a.to_dict() for a in _A.list_all()])
    await ws.send_text(json.dumps({"type": "agents_list", "data": rows}, default=str))


async def handle_add_agent(ws, cmd: dict):
    from openprogram.interfaces.server import server as _s
    from openprogram.interfaces.server.routes.catalog.agents import _short_text, _validated_patch
    from openprogram.runtime.agent_registry import manager as _A

    raw_effort = cmd.get("thinking_effort") or "medium"
    try:
        options = _validated_patch({"thinking_effort": raw_effort})
        thinking_effort = options.get("thinking_effort") or "medium"
        raw_id = cmd.get("id")
        if raw_id is not None and str(raw_id).strip():
            agent_id = _short_text(raw_id, "id", required=True, limit=40)
            name = _short_text(cmd.get("name") or "", "name", limit=80)
            a = await asyncio.to_thread(
                _A.create,
                agent_id,
                name=name,
                provider=str(cmd.get("provider") or ""),
                model_id=str(cmd.get("model") or ""),
                thinking_effort=thinking_effort,
                make_default=bool(cmd.get("default") or False),
            )
        else:
            name = _short_text(cmd.get("name"), "name", required=True, limit=80)
            a = await asyncio.to_thread(
                _A.create_from_name,
                name,
                provider=str(cmd.get("provider") or ""),
                model_id=str(cmd.get("model") or ""),
                thinking_effort=thinking_effort,
                make_default=bool(cmd.get("default") or False),
            )
    except (TypeError, ValueError) as exc:
        await ws.send_text(json.dumps({
            "type": "error",
            "data": {"message": str(exc)},
        }, default=str))
        return
    _s._broadcast(json.dumps({
        "type": "agent_changed",
        "data": {"action": "created", "agent": a.to_dict()},
    }, default=str))


async def handle_delete_agent(ws, cmd: dict):
    from openprogram.interfaces.server import server as _s
    from openprogram.runtime.agent_registry import manager as _A

    agent_id = cmd.get("id") or ""
    agent = await asyncio.to_thread(_A.get, agent_id)
    if agent is None:
        await ws.send_text(json.dumps({
            "type": "error",
            "data": {"message": "agent not found"},
        }, default=str))
        return
    if agent.default:
        await ws.send_text(json.dumps({
            "type": "error",
            "data": {"message": "the default agent cannot be deleted"},
        }, default=str))
        return
    await asyncio.to_thread(_A.delete, agent_id)
    _s._broadcast(json.dumps({
        "type": "agent_changed",
        "data": {"action": "deleted", "agent_id": agent_id},
    }, default=str))


async def handle_set_default_agent(ws, cmd: dict):
    from openprogram.interfaces.server import server as _s
    from openprogram.runtime.agent_registry import manager as _A
    a = await asyncio.to_thread(_A.set_default, cmd.get("id") or "")
    _s._broadcast(json.dumps({
        "type": "agent_changed",
        "data": {"action": "default_changed",
                 "agent_id": a.id, "agent": a.to_dict()},
    }, default=str))


ACTIONS = {
    "list_agents": handle_list_agents,
    "add_agent": handle_add_agent,
    "delete_agent": handle_delete_agent,
    "set_default_agent": handle_set_default_agent,
}
