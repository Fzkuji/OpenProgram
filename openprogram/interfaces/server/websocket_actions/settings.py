"""Settings WS actions: read + write user settings over the worker socket.

The TUI settings screen talks to these two actions over the SAME worker
WebSocket it already uses for ``list_models`` / ``set_default_agent`` —
no new transport. Both delegate to ``openprogram.state.settings`` (the one
source of truth), so the TUI, the ``setup`` CLI sections, and the web
pages all read and write the same validated settings.
"""
from __future__ import annotations

import asyncio
import json
import logging

from openprogram.host._platform.language import said

_log = logging.getLogger(__name__)


async def handle_get_settings(ws, cmd: dict):
    session_id = (cmd.get("session_id") or "").strip() or None
    # A conversation's own limits are read under its lock: off the loop.
    rows = await asyncio.to_thread(_settings_rows, session_id)
    await ws.send_text(json.dumps({"type": "settings", "data": rows}, default=str))


def _settings_rows(session_id: str | None):
    from openprogram.state.settings import get_settings
    resolved = None
    if session_id:
        from openprogram.runtime.jobs.resource_governance import (
            global_resource_limits,
            resolve_resource_limits,
            session_resource_limits,
        )
        resolved = resolve_resource_limits(
            global_resource_limits(),
            session=session_resource_limits(session_id),
        )
    return get_settings(resolved_resources=resolved)


async def handle_set_setting(ws, cmd: dict):
    from openprogram.host.worker.ports import with_port_owner_note
    from openprogram.interfaces.server.request_validation import (
        validate_set_setting_payload,
    )
    from openprogram.state.settings import set_setting

    raw_key = cmd.get("key") if isinstance(cmd, dict) and isinstance(cmd.get("key"), str) else ""
    try:
        key, value = validate_set_setting_payload(cmd, allow_extra_keys=True)
    except ValueError as exc:
        await ws.send_text(json.dumps({
            "type": "setting_result",
            "data": {"key": raw_key, "error": said(exc)},
        }, default=str))
        return
    res = await asyncio.to_thread(
        lambda: with_port_owner_note(key, set_setting(key, value))
    )
    await ws.send_text(json.dumps({
        "type": "setting_result", "data": {"key": key, **res},
    }, default=str))
    if key == "voice.cloud_policy" and not res.get("error"):
        try:
            from openprogram.interfaces.server import server as _srv
            _srv._broadcast(json.dumps({  # noqa: SLF001
                "type": "voice_policy_changed",
                "data": {"cloud_policy": res.get("value")},
            }, default=str))
        except Exception:
            _log.debug("voice_policy_changed broadcast skipped", exc_info=True)


ACTIONS = {
    "get_settings": handle_get_settings,
    "set_setting": handle_set_setting,
}
