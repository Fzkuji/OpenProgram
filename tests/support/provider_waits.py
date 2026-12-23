"""The waits between two requests to a provider, noted instead of waited.

A test that only replaced ``asyncio.sleep`` still took the whole time: the wait
looks at the clock of the loop until it is over, and turned round without rest.
"""
from __future__ import annotations

import asyncio

import pytest

from openprogram.models.providers.streams import stream_retry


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
