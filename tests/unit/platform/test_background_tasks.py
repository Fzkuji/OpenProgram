"""A task started without being awaited is kept until it ends and reports a failure.

The loop holds tasks only weakly: one nobody references can be collected
before it finishes (a SIGKILL escalation, a retired client's close).
"""
from __future__ import annotations

import asyncio
import logging

import pytest

from openprogram.host._platform import asyncio as platform_asyncio
from openprogram.host._platform.asyncio import run_in_background


def test_the_task_is_referenced_until_it_ends() -> None:
    async def main() -> None:
        go = asyncio.Event()

        async def later() -> None:
            await go.wait()

        task = run_in_background(later(), what="probe")
        assert task in platform_asyncio._background
        go.set()
        await task
        await asyncio.sleep(0)
        assert task not in platform_asyncio._background

    asyncio.run(main())


def test_a_failure_is_logged_with_what_the_task_was(caplog) -> None:
    async def broken() -> None:
        raise ValueError("boom")

    async def main() -> None:
        run_in_background(broken(), what="closing the probe")
        for _ in range(3):
            await asyncio.sleep(0)

    with caplog.at_level(logging.WARNING, logger="openprogram.host._platform.asyncio"):
        asyncio.run(main())
    assert any(record.getMessage() == "closing the probe failed" for record in caplog.records)


def test_without_a_running_loop_it_raises_and_closes_the_coroutine() -> None:
    async def never() -> None:
        raise AssertionError("must not run")

    coro = never()
    with pytest.raises(RuntimeError):
        run_in_background(coro, what="probe")
    assert coro.cr_frame is None
