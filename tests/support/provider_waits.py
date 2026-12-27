"""The waits between two requests to a provider, noted instead of waited.

A test that only replaced ``asyncio.sleep`` still took the whole time: the wait
looks at the clock of the loop until it is over, and turned round without rest.
"""
from __future__ import annotations

import asyncio
from importlib import import_module

import pytest

from openprogram.models.providers.streams import stream_retry


def set_stream_idle_limit(monkeypatch: pytest.MonkeyPatch, seconds: float) -> None:
    """Shorten the streaming layer's per-request timeout for this test only.

    The HTTP transport reads the same variable once, at import. Load its
    defaults first so a later Codex request cannot inherit this test's limit.
    """
    import_module("openprogram.models.providers.http_transport.timeouts")
    monkeypatch.setenv("OPENPROGRAM_STREAM_IDLE_TIMEOUT_S", str(seconds))


def no_provider_waits(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """No wait takes time from now on; the seconds of those a stop could have ended early."""
    waited: list[float] = []
    real = stream_retry._sleep_unless_aborted

    async def at_once(_seconds: float) -> None:
        return None

    async def noted(seconds, abort_check) -> None:
        if abort_check is None:
            return await real(seconds, abort_check)     # one ``asyncio.sleep``, which a test may replace again
        stream_retry._check_abort(abort_check)
        waited.append(seconds)

    monkeypatch.setattr(asyncio, "sleep", at_once)
    monkeypatch.setattr(stream_retry, "_sleep_unless_aborted", noted)
    return waited
