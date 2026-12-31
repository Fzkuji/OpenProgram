"""Live smoke test for Google Gemini Live session handshake (Work Order D3).

Connects to Google's Gemini Live bidirectional WebSocket endpoint using
``GeminiLiveBackend`` (default ``gemini-live-1``), verifies the session opens
cleanly, and disconnects immediately without generating audio. Skips cleanly
when no Google API key is configured.
"""
from __future__ import annotations

import asyncio
import os

import pytest

from openprogram.models.gateway import key_scope
from openprogram.programs.applications.live_control.codex_voice import voice_prompt
from openprogram.programs.applications.live_control.gemini_live import (
    DEFAULT_MODEL_ID,
    GeminiLiveBackend,
)
from openprogram.programs.applications.live_control.realtime import realtime_tools_for_mode

pytestmark = [pytest.mark.live, pytest.mark.slow]


def _resolve_google_api_key() -> tuple[str | None, bool]:
    """Return ``(api_key, from_env)`` when a Google API key is available."""
    env_key = (os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY") or "").strip()
    if env_key:
        return env_key, True
    if os.environ.get("OPENPROGRAM_TEST_LIVE") != "1":
        return None, False
    try:
        from openprogram.models.auth.resolver import resolve_store_api_key_sync

        stored = (resolve_store_api_key_sync("google") or "").strip()
        if stored:
            return stored, False
    except Exception:
        return None, False
    return None, False


def test_gemini_live_connect_and_disconnect(monkeypatch: pytest.MonkeyPatch) -> None:
    api_key, from_env = _resolve_google_api_key()
    if not api_key:
        pytest.skip(
            "Google API key not available (set GEMINI_API_KEY / GOOGLE_API_KEY, "
            "or configure a Google API key and run with OPENPROGRAM_TEST_LIVE=1)"
        )

    model_ref = (os.environ.get("GEMINI_LIVE_MODEL") or f"google/{DEFAULT_MODEL_ID}").strip()
    if from_env:
        monkeypatch.setattr(key_scope, "key_allows", lambda _o, _m: "allowed")

    async def scenario() -> None:
        backend = GeminiLiveBackend(
            model_ref,
            api_key=api_key if from_env else None,
            connect_timeout_s=10.0,
            idle_disconnect_s=0.0,
        )
        try:
            await backend.connect(voice_prompt("background"), realtime_tools_for_mode("background"))
            assert backend._session is not None
        finally:
            await backend.close()
            assert backend._session is None

    asyncio.run(scenario())
