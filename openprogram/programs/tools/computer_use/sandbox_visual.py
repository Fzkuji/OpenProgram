"""Opt-in sandbox & mesh visual browser/desktop tools with human takeover support."""
from __future__ import annotations

import asyncio
import json
from typing import Any

from openprogram.programs._host.runtime import ToolReturn, function


def _tool_check_fn() -> bool:
    return True


def _visual_mgr():
    from openprogram.operations.visual_session_manager import get_visual_session_manager

    return get_visual_session_manager()


def _resolve_run_ids(
    session_id: str | None = None,
    execution_id: str | None = None,
) -> tuple[str | None, str | None]:
    from openprogram.runtime.execution.run_control import (
        get_current_execution_id,
        get_current_session_id,
    )

    eff_session_id = session_id if session_id is not None else get_current_session_id()
    eff_execution_id = execution_id if execution_id is not None else get_current_execution_id()
    return eff_session_id, eff_execution_id


async def _visual_session_open(
    host_kind: str = "sandbox",
    sandbox_id: str | None = None,
    node_id: str | None = None,
    mode: str = "cdp_browser",
    profile_volume_id: str | None = None,
    initial_url: str | None = None,
    viewport_width: int = 1280,
    viewport_height: int = 800,
    workspace_id: str = "default",
    session_id: str | None = None,
    execution_id: str | None = None,
    **kw: Any,
) -> ToolReturn:
    del kw
    mgr = _visual_mgr()
    eff_session_id, eff_execution_id = _resolve_run_ids(session_id, execution_id)
    try:
        res = await asyncio.to_thread(
            mgr.open_session,
            workspace_id=workspace_id,
            host_kind=host_kind,
            sandbox_id=sandbox_id,
            node_id=node_id,
            mode=mode,
            profile_volume_id=profile_volume_id,
            initial_url=initial_url,
            viewport_width=int(viewport_width),
            viewport_height=int(viewport_height),
            session_id=eff_session_id,
            execution_id=eff_execution_id,
            actor_principal="agent",
        )
    except Exception as exc:
        return ToolReturn(text=f"Error opening visual session: {exc}", is_error=True)
    return ToolReturn(text=json.dumps(res, separators=(",", ":"), sort_keys=True))


async def _visual_act(
    visual_id: str,
    action: str,
    args: dict[str, Any] | None = None,
    workspace_id: str = "default",
    session_id: str | None = None,
    **kw: Any,
) -> ToolReturn:
    del kw
    mgr = _visual_mgr()
    eff_ws = str(workspace_id or "default").strip() or "default"
    eff_session_id, _ = _resolve_run_ids(session_id, None)
    try:
        res = await asyncio.to_thread(
            mgr.execute_action,
            visual_id,
            action=action,
            args=args,
            actor="agent",
            actor_principal="agent",
            workspace_id=eff_ws,
            session_id=eff_session_id,
        )
    except Exception as exc:
        return ToolReturn(text=f"Error executing visual action: {exc}", is_error=True)
    return ToolReturn(text=json.dumps(res, separators=(",", ":"), sort_keys=True))


async def _visual_snapshot(
    visual_id: str,
    workspace_id: str = "default",
    session_id: str | None = None,
    **kw: Any,
) -> ToolReturn:
    del kw
    mgr = _visual_mgr()
    eff_ws = str(workspace_id or "default").strip() or "default"
    eff_session_id, _ = _resolve_run_ids(session_id, None)
    try:
        res = await asyncio.to_thread(
            mgr.capture_snapshot,
            visual_id,
            workspace_id=eff_ws,
            session_id=eff_session_id,
            actor="agent",
            actor_principal="agent",
        )
    except Exception as exc:
        return ToolReturn(text=f"Error capturing visual snapshot: {exc}", is_error=True)
    return ToolReturn(text=json.dumps(res, separators=(",", ":"), sort_keys=True))


async def _request_human_takeover(
    visual_id: str,
    reason: str = "Human verification required",
    ttl_s: float = 900.0,
    workspace_id: str = "default",
    execution_id: str | None = None,
    **kw: Any,
) -> ToolReturn:
    del kw
    mgr = _visual_mgr()
    eff_ws = str(workspace_id or "default").strip() or "default"
    _, eff_execution_id = _resolve_run_ids(None, execution_id)
    try:
        res = await asyncio.to_thread(
            mgr.request_human_takeover,
            visual_id,
            reason=reason,
            ttl_s=float(ttl_s),
            workspace_id=eff_ws,
            execution_id=eff_execution_id,
            actor_principal="agent",
        )
    except Exception as exc:
        return ToolReturn(text=f"Error requesting human takeover: {exc}", is_error=True)
    safe_out = {
        "visual_id": res["session"]["visual_id"],
        "status": res["session"]["status"],
        "wait_id": res.get("wait_id"),
        "takeover_url": res.get("takeover_url"),
        "expires_at": res.get("expires_at"),
    }
    return ToolReturn(text=json.dumps(safe_out, separators=(",", ":"), sort_keys=True))


async def _visual_session_close(
    visual_id: str,
    reason: str = "closed",
    save_profile: bool = True,
    workspace_id: str = "default",
    **kw: Any,
) -> ToolReturn:
    del kw
    mgr = _visual_mgr()
    eff_ws = str(workspace_id or "default").strip() or "default"
    try:
        res = await asyncio.to_thread(
            mgr.close_session,
            visual_id,
            workspace_id=eff_ws,
            save_profile=bool(save_profile),
            actor_principal="agent",
            reason=str(reason or "closed"),
        )
    except Exception as exc:
        return ToolReturn(text=f"Error closing visual session: {exc}", is_error=True)
    if res is None:
        return ToolReturn(text=f"Error closing visual session: visual session {visual_id!r} not found", is_error=True)
    return ToolReturn(text=json.dumps({"session": res}, separators=(",", ":"), sort_keys=True))


function(
    name="visual_session_open",
    description="Open a cloud sandbox or paired mesh-peer visual browser/desktop session.",
    parameters={
        "type": "object",
        "properties": {
            "host_kind": {"type": "string", "enum": ["sandbox", "mesh_node"]},
            "sandbox_id": {"type": "string"},
            "node_id": {"type": "string"},
            "mode": {"type": "string", "enum": ["cdp_browser", "xvfb_desktop"]},
            "profile_volume_id": {"type": "string"},
            "initial_url": {"type": "string"},
            "viewport_width": {"type": "integer", "minimum": 320, "maximum": 4096},
            "viewport_height": {"type": "integer", "minimum": 240, "maximum": 4096},
        },
        "required": ["host_kind"],
    },
    toolset=["visual_browser"],
    check_fn=_tool_check_fn,
)(_visual_session_open)

function(
    name="visual_act",
    description="Execute a hybrid DOM-ref or coordinate action inside a sandbox/mesh visual session.",
    parameters={
        "type": "object",
        "properties": {
            "visual_id": {"type": "string"},
            "action": {
                "type": "string",
                "enum": [
                    "navigate",
                    "click",
                    "double_click",
                    "move",
                    "type",
                    "keypress",
                    "scroll",
                    "clipboard_paste",
                    "wait",
                ],
            },
            "args": {"type": "object"},
        },
        "required": ["visual_id", "action"],
    },
    toolset=["visual_browser"],
    check_fn=_tool_check_fn,
)(_visual_act)

function(
    name="visual_snapshot",
    description="Capture taint-classified DOM/a11y state and viewport frame for a visual session.",
    parameters={
        "type": "object",
        "properties": {
            "visual_id": {"type": "string"},
        },
        "required": ["visual_id"],
    },
    toolset=["visual_browser"],
    check_fn=_tool_check_fn,
)(_visual_snapshot)

function(
    name="request_human_takeover",
    description="Pause agent actions and issue a signed human-takeover URL for CAPTCHA/2FA/SSO.",
    parameters={
        "type": "object",
        "properties": {
            "visual_id": {"type": "string"},
            "reason": {"type": "string"},
            "ttl_s": {"type": "number", "minimum": 30, "maximum": 3600},
        },
        "required": ["visual_id", "reason"],
    },
    toolset=["visual_browser"],
    check_fn=_tool_check_fn,
)(_request_human_takeover)

function(
    name="visual_session_close",
    description="Close an open sandbox or mesh-peer visual browser/desktop session.",
    parameters={
        "type": "object",
        "properties": {
            "visual_id": {"type": "string"},
            "reason": {"type": "string"},
            "save_profile": {"type": "boolean"},
        },
        "required": ["visual_id"],
    },
    toolset=["visual_browser"],
    check_fn=_tool_check_fn,
)(_visual_session_close)

__all__ = [
    "_request_human_takeover",
    "_tool_check_fn",
    "_visual_act",
    "_visual_session_close",
    "_visual_session_open",
    "_visual_snapshot",
]
