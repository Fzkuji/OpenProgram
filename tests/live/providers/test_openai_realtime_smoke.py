"""Live smoke test for OpenAI Realtime GA session handshake (Work Order D1).

Connects to OpenAI's Realtime GA WebSocket endpoint, sends ``session.update``,
waits for ``session.updated``, and immediately disconnects without generating
audio. Skips cleanly when no OpenAI API key is configured.
"""
from __future__ import annotations

import asyncio
import os

import pytest

from openprogram.models.gateway import key_scope, media, realtime as gw_rt
from openprogram.programs.applications.live_control.codex_voice import voice_prompt
from openprogram.programs.applications.live_control.realtime import (
    realtime_tools_for_mode,
    GatewayRealtimeBackend,
)

TOOLS = realtime_tools_for_mode("background")

pytestmark = [pytest.mark.live, pytest.mark.slow]


def _resolve_openai_api_key() -> tuple[str | None, bool]:
    """Return ``(api_key, from_env)`` if an OpenAI API key is available."""
    env_key = (os.environ.get("OPENAI_API_KEY") or "").strip()
    if env_key:
        return env_key, True
    if os.environ.get("OPENPROGRAM_TEST_LIVE") != "1":
        return None, False
    try:
        from openprogram.models.auth.resolver import resolve_store_api_key_sync

        stored = (resolve_store_api_key_sync("openai") or "").strip()
        if stored:
            return stored, False
    except Exception:
        return None, False
    return None, False


def test_openai_realtime_ga_connect_session_updated_and_disconnect(monkeypatch: pytest.MonkeyPatch) -> None:
    api_key, from_env = _resolve_openai_api_key()
    if not api_key:
        pytest.skip(
            "OpenAI API key not available (set OPENAI_API_KEY, or configure an OpenAI API key "
            "and run with OPENPROGRAM_TEST_LIVE=1)"
        )

    model_ref = (os.environ.get("OPENAI_REALTIME_MODEL") or "openai/gpt-realtime-2.1").strip()
    _, _, model_id = model_ref.partition("/")
    model_id = model_id or model_ref

    if from_env:
        monkeypatch.setattr(gw_rt, "resolve", lambda _asked: ("openai", model_id))
        monkeypatch.setattr(gw_rt, "url_of", lambda _p, m: f"wss://api.openai.com/v1/realtime?model={m}")
        monkeypatch.setattr(key_scope, "key_allows", lambda _o, _m: "allowed")
        monkeypatch.setattr(media, "_key", lambda _p: api_key)
        monkeypatch.setattr(media, "_api", lambda _p: "openai-responses")
        monkeypatch.setattr(media, "openai_base", lambda _p: "https://api.openai.com/v1")

    async def scenario() -> None:
        backend = GatewayRealtimeBackend(model_ref, connect_timeout_s=10.0)
        assert backend.beta == ""
        try:
            await backend.connect(voice_prompt("background"), TOOLS)
            assert backend._upstream is not None
        finally:
            await backend.close()
            assert backend._upstream is None

    asyncio.run(scenario())
