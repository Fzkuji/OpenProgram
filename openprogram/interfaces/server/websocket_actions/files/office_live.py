"""WebSocket bridge for live ONLYOFFICE editor registration and command replies.

Only an authenticated, unrestricted local owner WebSocket may register open
ONLYOFFICE editor tabs or answer live command requests. Every path is resolved
on a worker thread before reaching ``office_editor.live_bridge``.
"""
from __future__ import annotations

import asyncio
import os
from typing import Any

from .shared import _resolve


def _is_unrestricted_owner(ws) -> bool:
    scope = getattr(ws, "scope", None)
    if scope is None:
        return False
    from openprogram.runtime.execution.control.submission import trusted_runtime_actor

    actor = trusted_runtime_actor(scope, surface="interface")
    return bool(actor) and not actor.get("session_ids") and not actor.get("project_ids")


def _office_service(*, load_if_needed: bool = False):
    import sys

    if not load_if_needed and "openprogram.programs._host.services" not in sys.modules:
        return None
    if load_if_needed:
        from openprogram.host import runtime_facts

        runtime_facts.load_programs()
    from openprogram.programs._host import services

    return services.lookup("office_editor")


def _resolve_reported_editors(raw_editors: Any) -> list[dict[str, Any]]:
    if not isinstance(raw_editors, list):
        return []
    resolved: list[dict[str, Any]] = []
    for entry in raw_editors[:64]:
        if not isinstance(entry, dict):
            continue
        identity_key = entry.get("identity_key")
        kind = entry.get("kind")
        if not isinstance(identity_key, str) or not identity_key or kind not in {"word", "cell", "slide"}:
            continue
        identity_kind = entry.get("identity_kind")
        project_id = entry.get("project_id")
        rel_path = entry.get("path")
        file_name = entry.get("file_name")
        if identity_kind == "project" and isinstance(project_id, str) and project_id and isinstance(rel_path, str) and rel_path:
            target, error = _resolve(project_id.strip(), rel_path)
            if error or not target:
                continue
            resolved.append({
                "identity_key": identity_key,
                "kind": kind,
                "file_name": file_name if isinstance(file_name, str) and file_name else os.path.basename(target),
                "resolved_path": target,
                "editable": bool(entry.get("editable")),
                "project_id": project_id.strip(),
                "path": rel_path,
            })
        elif identity_kind == "attachment" and isinstance(rel_path, str) and os.path.isabs(rel_path):
            target = os.path.realpath(rel_path)
            resolved.append({
                "identity_key": identity_key,
                "kind": kind,
                "file_name": file_name if isinstance(file_name, str) and file_name else os.path.basename(target),
                "resolved_path": target,
                # Attachments are always read-only in OpenProgram.
                "editable": False,
                "project_id": "",
                "path": rel_path,
            })
    return resolved


def _make_sender(ws):
    def send_frame(payload: str) -> bool:
        from openprogram.interfaces.server import server as _server
        from openprogram.interfaces.server.ws_delivery import send_to_connection

        if ws not in _server._ws_connections or _server._loop is None:
            return False
        return send_to_connection(ws, payload, _server._loop)

    return send_frame


async def handle_office_live_register(ws, cmd: dict) -> None:
    """Register the open ONLYOFFICE editors hosted by this local owner window."""
    if not _is_unrestricted_owner(ws):
        return
    raw_editors = cmd.get("editors")
    if not isinstance(raw_editors, list):
        return

    def _register() -> None:
        # Empty unregister notices do not need to load Programs on startup.
        service = _office_service(load_if_needed=bool(raw_editors))
        if service is None:
            return
        resolved = _resolve_reported_editors(raw_editors)
        service.register_live_editors(ws, resolved, _make_sender(ws))

    await asyncio.to_thread(_register)


async def handle_office_live_result(ws, cmd: dict) -> None:
    """Deliver a live ONLYOFFICE command reply from the local owner window."""
    if not _is_unrestricted_owner(ws):
        return
    req_id = cmd.get("req_id")
    if not isinstance(req_id, str) or not req_id:
        return
    payload: dict[str, Any] = {"ok": bool(cmd.get("ok"))}
    if "result" in cmd and isinstance(cmd["result"], dict):
        payload["result"] = cmd["result"]
    if isinstance(cmd.get("error"), str) and cmd["error"]:
        payload["error"] = cmd["error"][:4096]
    if isinstance(cmd.get("reason_code"), str) and cmd["reason_code"]:
        payload["reason_code"] = cmd["reason_code"][:128]
    if isinstance(cmd.get("saved"), bool):
        payload["saved"] = cmd["saved"]

    def _deliver() -> None:
        service = _office_service(load_if_needed=False)
        if service is not None:
            service.receive_live_result(ws, req_id, payload)

    await asyncio.to_thread(_deliver)


def release_connection(ws) -> None:
    """Drop registered live Office editors when ``ws`` disconnects."""
    service = _office_service(load_if_needed=False)
    if service is not None:
        service.release_live_owner(ws)


__all__ = [
    "handle_office_live_register",
    "handle_office_live_result",
    "release_connection",
]
