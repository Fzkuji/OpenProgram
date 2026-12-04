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
    from openprogram.interfaces.server.request_validation import (
        validate_agent_create_payload,
    )
    from openprogram.runtime.agent_registry import manager as _A

    try:
        spec = validate_agent_create_payload(
            cmd,
            default_thinking_effort="medium",
            allow_blank_id=True,
        )
        creation = {
            "provider": spec.provider,
            "model_id": spec.model_id,
            "thinking_effort": spec.thinking_effort,
            "make_default": spec.make_default,
        }
        if spec.agent_id is not None:
            a = await asyncio.to_thread(_A.create, spec.agent_id, name=spec.name, **creation)
        else:
            a = await asyncio.to_thread(_A.create_from_name, spec.name, **creation)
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
    from openprogram.interfaces.server.request_validation import (
        validate_agent_delete,
    )
    from openprogram.runtime.agent_registry import manager as _A

    agent_id = cmd.get("id") or ""
    agent = await asyncio.to_thread(_A.get, agent_id)
    try:
        validate_agent_delete(agent)
    except (LookupError, PermissionError) as exc:
        await ws.send_text(json.dumps({
            "type": "error",
            "data": {"message": str(exc)},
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
