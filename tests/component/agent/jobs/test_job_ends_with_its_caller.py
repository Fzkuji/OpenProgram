"""A sub-agent does not work on for a call that was given up."""
from __future__ import annotations

import asyncio
import threading

import pytest

from openprogram.runtime.conversation import run_control
from openprogram.runtime.conversation.peer_agents.sub_agent_run import AgentTurnResult, run_agent_turn
from openprogram.runtime.execution.run_control.binding import _current_token
from openprogram.runtime.execution.run_control.tokens import CancellationToken
from openprogram.runtime.jobs import get_runner
from openprogram.runtime.jobs.runner import shutdown_runner
from openprogram.runtime.jobs.types import JobStatus
from openprogram.runtime.tool_calls.threads import run_in_thread
from tests.component.agent import async_job_support
from tests.component.agent.async_job_support import WORKER_START_TIMEOUT

store_fixture = async_job_support.store_fixture


class SubAgent:
    """Works until it is cancelled or the test lets it finish."""

    def __init__(self) -> None:
        self.job_id = ""
        self.works, self.cancelled, self.may_finish = threading.Event(), threading.Event(), threading.Event()

    def ask(self) -> AgentTurnResult:
        return run_agent_turn("p1", "look around", "main", branch_from="a1", caller_msg_id="a1",
                              on_accepted=lambda job: setattr(self, "job_id", job.id))

    def turn(self, cancel_event) -> AgentTurnResult:
        self.works.set()
        while not self.may_finish.wait(0.02):
            if cancel_event.is_set():
                self.cancelled.set()
                return AgentTurnResult(failed=True, error="cancelled")
        return AgentTurnResult(head_id="head", final_text="looked around")

    async def call_and_give_up(self) -> bool:
        """Ask it as a tool does, stop waiting once it works, and say whether it was cancelled."""
        call = asyncio.create_task(run_in_thread(self.ask))
        assert await asyncio.to_thread(self.works.wait, WORKER_START_TIMEOUT)
        call.cancel()
        cancelled = await asyncio.to_thread(self.cancelled.wait, WORKER_START_TIMEOUT)
        self.may_finish.set()
        await asyncio.gather(call, return_exceptions=True)
        return cancelled


@pytest.fixture
def sub_agent(store_fixture, monkeypatch):
    agent = SubAgent()

    def run(*, request, cancel_event, **_kwargs):
        if request.user_text == "ask another":
            return AgentTurnResult(head_id="a1", final_text=f"cancelled: {asyncio.run(agent.call_and_give_up())}")
        return agent.turn(cancel_event)

    monkeypatch.setattr("openprogram.runtime.jobs.runner.shared._broadcast", lambda *_a, **_k: None)
    monkeypatch.setattr(
        "openprogram.runtime.conversation.production_driver.AgentProductionDriver._default_turn_runner",
        staticmethod(run))
    yield agent
    agent.may_finish.set()
    shutdown_runner()


def _ended(sub_agent: SubAgent) -> tuple[JobStatus, str | None]:
    job = get_runner().await_job(sub_agent.job_id, timeout=WORKER_START_TIMEOUT)
    return job.status, job.reason_code


def test_a_sub_agent_is_cancelled_when_its_call_is_given_up(sub_agent):
    assert asyncio.run(sub_agent.call_and_give_up())
    assert _ended(sub_agent) == (JobStatus.CANCELLED, "cancel.parent")


def test_so_is_one_that_a_sub_agent_asked(sub_agent):
    """It works in the place of the one that asked, which goes on."""
    outer = get_runner().spawn_job(session_id="p1", prompt="ask another", agent_id="main", parent_msg_id="a1")
    job = get_runner().await_job(outer, timeout=3 * WORKER_START_TIMEOUT)

    assert (job.status, job.result_text) == (JobStatus.COMPLETED, "cancelled: True")
    assert _ended(sub_agent) == (JobStatus.CANCELLED, "cancel.parent")


def test_a_worker_that_is_stopping_leaves_the_sub_agent_to_the_next_one(sub_agent, monkeypatch):
    stopping = [True]

    async def drive():
        token = CancellationToken("p1", "turn")
        _current_token.set(token)
        call = asyncio.create_task(run_in_thread(sub_agent.ask))
        assert await asyncio.to_thread(sub_agent.works.wait, WORKER_START_TIMEOUT)
        monkeypatch.setattr(run_control._worker_stopping, "is_set", lambda: stopping[0])
        token.cancel()
        cancelled = await asyncio.to_thread(sub_agent.cancelled.wait, 0.3)
        stopping[0] = False
        sub_agent.may_finish.set()
        return cancelled, (await call).final_text

    assert asyncio.run(drive()) == (False, "looked around")
