"""The native app window an Agent operates, for the conversation's preview.

A GUI step that acted on a macOS window returns that window's identity as
``window`` (window_id, pid, app_name) together with the screenshot it
observed. ``target`` is not used for it: that word is the address a
computer-use call writes (``type="window"``, ``device="lab"``). The worker keeps the latest frame per conversation and tells the
App, so the chat preview follows desktop apps the way it follows web pages.
Frames live in memory only: they are what the Agent saw, not a record.

A built-in application an Agent uses through its resource provider is
announced the same way (``application.used``), so the preview follows it too.
"""
from __future__ import annotations

import logging
import math
import threading
import time
from pathlib import Path
from typing import Any, Callable, Mapping
from uuid import uuid4

_log = logging.getLogger(__name__)

_MAX_FRAME_BYTES = 8 * 1024 * 1024
_FRAME_KEYS = ("screenshot_artifact", "img_path")
_lock = threading.Lock()
_latest: dict[str, dict[str, Any]] = {}


def operated_window(output: Any) -> dict[str, Any] | None:
    """The window a function result says it acted on, if it names one."""
    if not isinstance(output, Mapping):
        return None
    window = output.get("window")
    if not isinstance(window, Mapping):
        return None
    window_id, pid, app_name = window.get("window_id"), window.get("pid"), window.get("app_name")
    if type(window_id) is not int or window_id <= 0 or type(pid) is not int or not isinstance(app_name, str):
        return None
    out: dict[str, Any] = {"window_id": window_id, "pid": pid, "app_name": app_name[:120]}
    launch = window.get("launch_time")
    if isinstance(launch, str) and launch:
        out["launch_time"] = launch[:120]
    window_title = window.get("window_title")
    if isinstance(window_title, str) and window_title:
        out["window_title"] = window_title[:200]
    return out


def _frame_path(value: Any, depth: int = 0) -> Path | None:
    if depth > 3:
        return None
    if isinstance(value, Mapping):
        for key in _FRAME_KEYS:
            path = value.get(key)
            if isinstance(path, str) and path.lower().endswith(".png"):
                candidate = Path(path)
                if candidate.is_file():
                    return candidate
        for item in value.values():
            found = _frame_path(item, depth + 1)
            if found is not None:
                return found
    return None


def _read_frame(output: Mapping[str, Any]) -> bytes | None:
    raw = output.get("frame")
    if isinstance(raw, bytes):
        return raw if len(raw) <= _MAX_FRAME_BYTES else None
    path = _frame_path(output)
    if path is None:
        return None
    try:
        if path.stat().st_size > _MAX_FRAME_BYTES:
            return None
        # Read now: the harness may delete its capture after the step.
        return path.read_bytes()
    except OSError:
        return None


def _owner() -> tuple[str | None, str | None]:
    try:
        from openprogram.host.processes import current_owner
        session_id, execution_id, _ = current_owner()
        return session_id, execution_id
    except Exception:
        from openprogram.state.facts import execution as execution_facts
        return execution_facts.current_session_id(), execution_facts.current_execution_id()


_forward: Callable[[dict[str, Any]], None] | None = None


def forward_to_parent(sink: Callable[[dict[str, Any]], None] | None) -> None:
    """In an agentic subprocess, hand windows to the worker instead of keeping them."""
    global _forward
    _forward = sink


def note_operated_window(output: Any, *, session_id: str | None = None) -> None:
    """Record the window a finished function acted on and tell the App."""
    window = operated_window(output)
    if window is None:
        return
    owner_session, execution_id = _owner()
    resolved_session = owner_session or (session_id if isinstance(session_id, str) and session_id else None)
    observed = {**window, "execution_id": execution_id or "", "frame": _read_frame(output)}
    if _forward is not None:
        _forward(observed)
        return
    if resolved_session:
        record_operated_window(observed, session_id=resolved_session)


def record_operated_window(
    observed: Mapping[str, Any], *, session_id: str, execution_id: str | None = None,
) -> None:
    """Keep the latest window of a conversation and announce it.

    The caller names the conversation; a subprocess's own claim is not used.
    """
    window = operated_window({"window": observed})
    if window is None or not session_id:
        return
    frame = observed.get("frame")
    frame = frame if isinstance(frame, bytes) and 0 < len(frame) <= _MAX_FRAME_BYTES else None
    owner = str(execution_id or observed.get("execution_id") or "")
    with _lock:
        previous = _latest.get(session_id) or {}
        same_owner = (
            bool(owner) and previous.get("execution_id") == owner
            and all(previous.get(key) == window[key] for key in ("window_id", "pid", "app_name"))
            and ("launch_time" not in window or window["launch_time"] == previous.get("launch_time"))
        )
        if same_owner and "launch_time" in previous:
            window["launch_time"] = previous["launch_time"]
        title = window.get("window_title") or (previous.get("window_title") if same_owner else None)
        # A sequence orders observations within a Worker. An image ID names
        # one capture even after a restart resets the sequence or clock.
        frame_id = uuid4().hex if frame is not None else None
        if frame is None and same_owner:
            frame, frame_id = previous.get("frame"), previous.get("frame_id")
        entry = {
            **window,
            **({"window_title": title} if isinstance(title, str) and title else {}),
            "session_id": session_id,
            "execution_id": owner,
            "sequence": int(previous.get("sequence") or 0) + 1,
            "at": time.time(),
            "frame": frame,
            "frame_id": frame_id,
        }
        _latest[session_id] = entry
    try:
        from openprogram.host import runtime_facts
        runtime_facts.broadcast({"type": "native.window", "data": public_window(entry)})
    except Exception:
        _log.debug("native window broadcast failed", exc_info=True)


_action_sequence = 0


def note_action_point(app_name: str, point: tuple[float, float], action: str) -> None:
    """Tell the App where on screen an Agent step lands, for its agent cursor.

    ``point`` is in screen points with the origin at the top left of the main
    display, the space both macOS accessibility frames and Electron use.
    """
    global _action_sequence
    x, y = float(point[0]), float(point[1])
    with _lock:
        _action_sequence += 1
        sequence = _action_sequence
    session_id, execution_id = _owner()
    observed = {"kind": "action", "x": x, "y": y, "action": str(action)[:40],
                "app_name": str(app_name)[:120], "sequence": sequence, "execution_id": execution_id or ""}
    if _forward is not None:
        _forward(observed)
        return
    if session_id:
        record_action_point(observed, session_id=session_id)


def control_owner() -> tuple[str | None, str | None]:
    """The conversation and run of the calling step, for reports made off its thread."""
    return _owner()


def note_control(observed: Mapping[str, Any], *, owner: Any = None) -> None:
    """Tell the App where the window an Agent controls is, or that control ended."""
    session_id = owner[0] if isinstance(owner, tuple) and owner else None
    observed = {**observed, "kind": "control"}
    if _forward is not None:
        _forward(observed)
        return
    if session_id:
        record_control(observed, session_id=session_id)


def _rect(value: Any) -> list[float] | None:
    if not isinstance(value, (list, tuple)) or len(value) != 4:
        return None
    try:
        rect = [float(v) for v in value]
    except (TypeError, ValueError):
        return None
    return rect if all(math.isfinite(v) for v in rect) and rect[2] >= 0 and rect[3] >= 0 else None


def record_control(observed: Mapping[str, Any], *, session_id: str) -> None:
    """Announce a controlled window's place to the conversation's App windows."""
    window_id = observed.get("window_id")
    if type(window_id) is not int or not session_id:
        return
    occluders = observed.get("occluders")
    data = {
        "session_id": session_id, "window_id": window_id, "active": observed.get("active") is True,
        "app_name": str(observed.get("app_name") or "")[:120],
        "frame": _rect(observed.get("frame")), "buttons": _rect(observed.get("buttons")),
        "occluders": [r for r in (_rect(o) for o in occluders[:32]) if r] if isinstance(occluders, list) else [],
        "at": time.time(),
    }
    try:
        from openprogram.host import runtime_facts
        runtime_facts.broadcast({"type": "native.control", "data": data})
    except Exception:
        _log.debug("native control broadcast failed", exc_info=True)


def record_action_point(observed: Mapping[str, Any], *, session_id: str) -> None:
    """Announce one step's screen point to the conversation's App windows."""
    try:
        x, y, sequence = float(observed["x"]), float(observed["y"]), int(observed["sequence"])
    except (KeyError, TypeError, ValueError):
        return
    if not session_id:
        return
    data = {"session_id": session_id, "x": x, "y": y, "sequence": sequence, "at": time.time(),
            "action": str(observed.get("action") or "")[:40], "app_name": str(observed.get("app_name") or "")[:120]}
    if type(observed.get("window_id")) is int:
        data["window_id"] = observed["window_id"]
        # The native event and the session event describe the same step.
        if isinstance(observed.get("at"), (float, int)):
            data["at"] = observed["at"]
    try:
        from openprogram.host import runtime_facts
        runtime_facts.broadcast({"type": "native.action", "data": data})
    except Exception:
        _log.debug("native action broadcast failed", exc_info=True)


_application_sequences: dict[str, int] = {}


def note_used_application(application_id: str, instance_id: str, title: str = "") -> None:
    """Tell the App that an Agent step used an instance of a built-in application.

    Never raises: the step it reports has already happened.
    """
    try:
        if not isinstance(application_id, str) or not isinstance(instance_id, str):
            return
        if not application_id or not instance_id:
            return
        session_id, execution_id = _owner()
        observed = {"kind": "application", "application_id": application_id[:200],
                    "instance_id": instance_id[:200], "title": str(title or "")[:200],
                    "execution_id": execution_id or ""}
        if _forward is not None:
            _forward(observed)
            return
        if session_id:
            record_used_application(observed, session_id=session_id)
    except Exception:
        _log.debug("used application not announced", exc_info=True)


def record_used_application(
    observed: Mapping[str, Any], *, session_id: str, execution_id: str | None = None,
) -> None:
    """Announce the application instance a conversation's Agent used.

    The caller names the conversation; a subprocess's own claim is not used.
    """
    application_id, instance_id = observed.get("application_id"), observed.get("instance_id")
    if not session_id or not isinstance(application_id, str) or not isinstance(instance_id, str):
        return
    if not application_id or not instance_id:
        return
    with _lock:
        sequence = _application_sequences.get(session_id, 0) + 1
        _application_sequences[session_id] = sequence
    data = {
        "session_id": session_id,
        "execution_id": str(execution_id or observed.get("execution_id") or ""),
        "application_id": application_id[:200], "instance_id": instance_id[:200],
        "title": str(observed.get("title") or "")[:200], "sequence": sequence, "at": time.time(),
    }
    try:
        from openprogram.host import runtime_facts
        runtime_facts.broadcast({"type": "application.used", "data": data})
    except Exception:
        _log.debug("used application broadcast failed", exc_info=True)


def public_window(entry: Mapping[str, Any]) -> dict[str, Any]:
    out = {
        key: entry[key]
        for key in ("session_id", "execution_id", "window_id", "pid", "app_name", "sequence", "at")
    }
    if isinstance(entry.get("window_title"), str) and entry["window_title"]:
        out["window_title"] = entry["window_title"]
    out["has_frame"] = entry.get("frame") is not None
    if out["has_frame"]:
        out["frame_id"] = entry["frame_id"]
    return out


def latest_window(session_id: str) -> dict[str, Any] | None:
    with _lock:
        entry = _latest.get(session_id)
        return dict(entry) if entry else None


__all__ = [
    "control_owner", "forward_to_parent", "latest_window", "note_action_point", "note_control",
    "note_operated_window", "note_used_application", "operated_window", "public_window", "record_action_point",
    "record_control", "record_operated_window", "record_used_application",
]
