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


def _extract_snapshot_frame(snap: Any) -> tuple[bytes | None, float | None, float | None, float]:
    """Extract raw image bytes and CSS viewport geometry from a visual snapshot payload.

    Handles both the nested ``VisualSessionManager.capture_snapshot()`` shape
    (``{"session": {...}, "snapshot": {"frame": {...}}}``) and flat/legacy dicts
    (``{"frame": {...}}`` or top-level image fields).
    """
    if not isinstance(snap, dict):
        return None, None, None, 1.0
    import base64

    frame_bytes: bytes | None = None
    viewport_w: float | None = None
    viewport_h: float | None = None
    frame_w: float | None = None
    frame_h: float | None = None
    dpi_scale: float | None = None

    def _read_viewport(obj: dict[str, Any]) -> None:
        nonlocal viewport_w, viewport_h, dpi_scale
        if viewport_w is None and isinstance(obj.get("viewport_width"), (int, float)) and obj["viewport_width"] > 0:
            viewport_w = float(obj["viewport_width"])
        if viewport_h is None and isinstance(obj.get("viewport_height"), (int, float)) and obj["viewport_height"] > 0:
            viewport_h = float(obj["viewport_height"])
        if dpi_scale is None:
            for dk in ("dpi_scale", "device_scale_factor", "scale"):
                if isinstance(obj.get(dk), (int, float)) and obj[dk] > 0:
                    dpi_scale = float(obj[dk])
                    break

    def _read_frame_dims(obj: dict[str, Any]) -> None:
        nonlocal frame_w, frame_h
        if frame_w is None and isinstance(obj.get("width"), (int, float)) and obj["width"] > 0:
            frame_w = float(obj["width"])
        if frame_h is None and isinstance(obj.get("height"), (int, float)) and obj["height"] > 0:
            frame_h = float(obj["height"])

    session_obj = snap.get("session") if isinstance(snap.get("session"), dict) else None
    snapshot_obj = snap.get("snapshot") if isinstance(snap.get("snapshot"), dict) else None

    for container in (session_obj, snapshot_obj, snap):
        if isinstance(container, dict):
            _read_viewport(container)

    # Prefer nested snapshot.frame (real VisualSessionManager layout), then top-level frame, then snapshot/snap.
    frame_sources: list[Any] = []
    if snapshot_obj is not None and "frame" in snapshot_obj:
        frame_sources.append(snapshot_obj["frame"])
    if "frame" in snap:
        frame_sources.append(snap["frame"])

    candidates: list[dict[str, Any]] = []
    for src in frame_sources:
        if isinstance(src, (bytes, bytearray)) and src and frame_bytes is None:
            frame_bytes = bytes(src)
        elif isinstance(src, dict):
            _read_viewport(src)
            _read_frame_dims(src)
            candidates.append(src)
    for container in (snapshot_obj, snap):
        if isinstance(container, dict):
            _read_frame_dims(container)
            candidates.append(container)

    if frame_bytes is None:
        for container in candidates:
            for key in ("image_bytes", "frame_bytes", "png_bytes", "jpeg_bytes"):
                raw = container.get(key)
                if isinstance(raw, (bytes, bytearray)) and raw:
                    frame_bytes = bytes(raw)
                    break
            if frame_bytes is not None:
                break
            for key in ("data_b64", "frame_b64", "image_b64", "png_b64", "jpeg_b64", "screenshot_b64", "data"):
                raw = container.get(key)
                if isinstance(raw, str) and raw.strip():
                    text = raw.strip()
                    if text.startswith("data:") and "," in text:
                        text = text.split(",", 1)[1]
                    try:
                        frame_bytes = base64.b64decode(text, validate=True)
                        break
                    except ValueError:
                        continue
            if frame_bytes is not None:
                break

    logical_w = viewport_w if viewport_w is not None else frame_w
    logical_h = viewport_h if viewport_h is not None else frame_h
    eff_dpi = dpi_scale if dpi_scale is not None else 1.0
    if dpi_scale is None and frame_bytes and logical_w and logical_w > 0:
        from openprogram.models.providers.shared.image_scaling import sides

        header_w, _header_h = sides(lambda count: frame_bytes[:count])
        if header_w > 0 and header_w > logical_w * 1.05:
            eff_dpi = round(header_w / logical_w, 4)
    return frame_bytes, logical_w, logical_h, eff_dpi


_VISUAL_GROUNDABLE_ACTIONS = frozenset({"click", "double_click", "move", "scroll"})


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
    eff_args = dict(args) if isinstance(args, dict) else args
    grounding_payload: dict[str, Any] | None = None

    fallback_ref_desc: str | None = None

    async def _run_visual_grounding(desc: str, base_args: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
        def _load_grounding():
            from .computer_use import vision_grounding

            return vision_grounding

        snap = await asyncio.to_thread(
            mgr.capture_snapshot,
            visual_id,
            workspace_id=eff_ws,
            session_id=eff_session_id,
            actor="agent",
            actor_principal="agent",
        )
        frame_bytes, vw, vh, dpi_scale = _extract_snapshot_frame(snap)
        if not frame_bytes:
            raise ValueError("vision grounding requires a snapshot frame")
        vg = await asyncio.to_thread(_load_grounding)
        meta = vg.ScreenshotMeta.from_image(
            frame_bytes,
            logical_width=vw,
            logical_height=vh,
            dpi_scale=dpi_scale,
        )
        grounded = await vg.ground_visual_async(
            frame_bytes,
            desc,
            meta=meta,
            context_hint=f"visual_id={visual_id} action={action}",
        )
        next_args = {
            k: v for k, v in base_args.items() if k not in ("target_description", "ground_visual", "ref")
        }
        # CDP Input.dispatchMouseEvent and VirtualViewportDriver operate in CSS viewport logical pixels.
        next_args["x"] = int(round(grounded.logical_x))
        next_args["y"] = int(round(grounded.logical_y))
        return next_args, grounded.to_dict()

    if action in _VISUAL_GROUNDABLE_ACTIONS and isinstance(eff_args, dict):
        target_desc = str(eff_args.get("target_description") or "").strip()
        ground_visual_flag = bool(eff_args.get("ground_visual"))
        if ground_visual_flag and not target_desc:
            return ToolReturn(
                text="Error executing visual action: ground_visual=True requires target_description",
                is_error=True,
            )
        if target_desc and (
            ground_visual_flag
            or (eff_args.get("x") is None and eff_args.get("y") is None and eff_args.get("ref") is None)
        ):
            try:
                eff_args, grounding_payload = await _run_visual_grounding(target_desc, eff_args)
            except Exception as exc:
                return ToolReturn(text=f"Error executing visual action: {exc}", is_error=True)
        elif target_desc and eff_args.get("ref") is not None:
            fallback_ref_desc = target_desc
            eff_args = {k: v for k, v in eff_args.items() if k not in ("target_description", "ground_visual")}

    try:
        res = await asyncio.to_thread(
            mgr.execute_action,
            visual_id,
            action=action,
            args=eff_args,
            actor="agent",
            actor_principal="agent",
            workspace_id=eff_ws,
            session_id=eff_session_id,
        )
    except Exception as exc:
        if fallback_ref_desc is None or not isinstance(eff_args, dict):
            return ToolReturn(text=f"Error executing visual action: {exc}", is_error=True)
        try:
            grounded_args, grounding_payload = await _run_visual_grounding(fallback_ref_desc, eff_args)
            res = await asyncio.to_thread(
                mgr.execute_action,
                visual_id,
                action=action,
                args=grounded_args,
                actor="agent",
                actor_principal="agent",
                workspace_id=eff_ws,
                session_id=eff_session_id,
            )
        except Exception as fallback_exc:
            return ToolReturn(text=f"Error executing visual action: {fallback_exc}", is_error=True)
    if grounding_payload is not None and isinstance(res, dict):
        res = {**res, "vision_grounding": grounding_payload}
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
