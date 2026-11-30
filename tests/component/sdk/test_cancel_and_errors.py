"""Stopping a turn, and the errors a client gets for a wrong credential or
no Worker."""
from __future__ import annotations

import asyncio

import pytest

from openprogram.interfaces.sdk import (
    AsyncOpenProgram,
    AuthenticationError,
    OpenProgram,
    WorkerNotFound,
)
from tests.support.live_worker import Hold, Say


def test_a_cancelled_turn_ends_cancelled_with_the_text_so_far(worker):
    worker.model.reply(Say("Thinking"), Hold())

    async def go():
        async with AsyncOpenProgram(url=worker.url, token=worker.token) as op:
            turn = await op.session().send("take your time")
            while not worker.model.held.is_set():
                await asyncio.sleep(0.02)
            await turn.cancel()
            return await asyncio.wait_for(turn.result(), 30)

    result = asyncio.run(go())
    assert result.status == "cancelled"
    assert result.text == "Thinking"


def test_the_blocking_client_cancels_too(worker):
    worker.model.reply(Hold())
    with OpenProgram(url=worker.url, token=worker.token) as op:
        session = op.session()
        turn = session.send("wait")
        assert worker.model.held.wait(30)
        turn.cancel()
        assert turn.result().status == "cancelled"
        worker.wait_idle(session.id)


def test_a_wrong_token_is_an_authentication_error(worker):
    with pytest.raises(AuthenticationError):
        with OpenProgram(url=worker.url, token="not-the-token"):
            pass


def test_no_worker_is_worker_not_found(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(tmp_path / "empty"))
    with pytest.raises(WorkerNotFound):
        with OpenProgram(start=False):
            pass
