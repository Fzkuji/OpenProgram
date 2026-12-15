"""An MCP server's request for input is announced on the event bus.

Claude Code's Notification hooks subscribe to ``notification.emit``; a
request no handler answers waits for the user, so the hooks hear of it.
"""
from __future__ import annotations

import asyncio
import types

from openprogram.extensions.mcp.elicitation import elicitation_callback, reset_elicitation_registry
from openprogram.runtime.events import get_event_bus


def test_a_request_waiting_for_the_user_is_announced(monkeypatch):
    monkeypatch.setenv("OPENPROGRAM_MCP_ELICITATION_TIMEOUT_S", "0.05")
    reset_elicitation_registry()
    heard = []
    unsubscribe = get_event_bus().subscribe(heard.append, types={"notification.emit"})
    try:
        result = asyncio.run(elicitation_callback(None, types.SimpleNamespace(message="Token?")))
    finally:
        unsubscribe()
        reset_elicitation_registry()
    assert result.action in {"decline", "cancel"}
    [event] = heard
    assert event.payload["kind"] == "mcp.elicitation"
    assert event.payload["message"] == "Token?"
    assert event.payload["level"] == "info" and event.payload["title"]
