"""``list_harnesses``, ``check_harness`` and ``update_harness``: the outside agents on the machine a
conversation runs on.

An action naming a conversation or project of another machine is forwarded
to that machine's Worker (``remote_machines.forward``), so the answer is
always about the computer the conversation's turns run on. An SSH host and a
WSL distribution have no Worker: the agents there are read over the
connection commands use (``harnesses.machine``), for the conversation's
project or, before a new conversation's first message, the ``project_id`` chosen.

``list_harnesses`` with a ``harness`` reads that one alone: what a conversation that runs in it
asks for, so that opening it starts no other agent.
"""
from __future__ import annotations

import asyncio
import json


def _machine(cmd: dict):
    from openprogram.runtime.harnesses.machine import asked_about
    return asked_about(session_id=str(cmd.get("session_id") or ""), project_id=str(cmd.get("project_id") or ""))


def _list(cmd: dict) -> dict:
    from openprogram.runtime.harnesses.machine import MachineAgentError
    from openprogram.runtime.harnesses.models import list_harnesses
    try:
        machine = _machine(cmd)
    except MachineAgentError as exc:
        return {"harnesses": [], "machine_error": str(exc), "machine_error_code": exc.code, "machine_name": exc.machine}
    rows = list_harnesses(refresh=bool(cmd.get("refresh")), machine=machine, only=str(cmd.get("harness") or ""))
    return {"harnesses": rows, **({"machine": {"id": machine.id, "name": machine.name}} if machine is not None else {})}


async def handle_list_harnesses(ws, cmd: dict):
    listing = await asyncio.to_thread(_list, cmd)
    await ws.send_text(json.dumps({"type": "harnesses_list", "data": {
        "action": "list_harnesses",
        "request_id": cmd.get("request_id"), "session_id": cmd.get("session_id"),
        **listing,
    }}))


def _check(cmd: dict) -> dict:
    from openprogram.runtime.harnesses.machine import MachineAgentError
    from openprogram.runtime.harnesses.models import check_harness
    harness = str(cmd.get("harness") or "")
    try:
        return check_harness(harness, _machine(cmd))
    except MachineAgentError as exc:
        return {"id": harness, "label": harness, "installed": False, "checkError": str(exc)}


async def handle_check_harness(ws, cmd: dict):
    """Ask an agent whether it is signed in and which models it has."""
    entry = await asyncio.to_thread(_check, cmd)
    await ws.send_text(json.dumps({"type": "harness_checked", "data": {
        "action": "check_harness",
        "request_id": cmd.get("request_id"), "session_id": cmd.get("session_id"),
        **({"harness": entry} if entry else {"error": "unknown_harness"}),
    }}))


async def handle_update_harness(ws, cmd: dict):
    """Update a harness (Codex) on the conversation's machine with its own installer."""
    def update() -> dict:
        from openprogram.runtime.harnesses.machine import MachineAgentError
        from openprogram.runtime.harnesses.models import update_harness

        try:
            machine = _machine(cmd)
        except MachineAgentError as exc:
            return {"ok": False, "error": str(exc)}
        if machine is not None:
            # The installer there may ask for a password, and OpenProgram installs nothing on another machine.
            return {"ok": False, "error": f"Update it in a terminal on {machine.name}."}
        return update_harness(str(cmd.get("harness") or ""))

    result = await asyncio.to_thread(update)
    await ws.send_text(json.dumps({"type": "harness_updated", "data": {
        "action": "update_harness",
        "request_id": cmd.get("request_id"), "session_id": cmd.get("session_id"),
        **result,
    }}))


ACTIONS = {"list_harnesses": handle_list_harnesses, "check_harness": handle_check_harness,
           "update_harness": handle_update_harness}
