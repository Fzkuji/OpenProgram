"""A swarm task keeps its queue lease while it runs, and starts once.

The real orchestrator and SQLite queue with short leases. Two orchestrators on
one adapter stand for two Workers that share a queue.
"""
from __future__ import annotations

import asyncio
import time

import pytest

from openprogram.runtime.conversation.peer_agents.swarm_orchestrator import (
    DistributedSwarmOrchestrator, SwarmTaskOutcome, SwarmTaskSpec,
)
from openprogram.state.backend_adapter import LocalSQLiteStateAdapter
from openprogram.state.store.project.work_board import close_work_boards

LEASE_S = 1.0


@pytest.fixture
def adapter(tmp_path, monkeypatch):
    monkeypatch.setattr("openprogram.state.paths.get_state_dir", lambda: tmp_path / "state")
    adapter = LocalSQLiteStateAdapter(tmp_path / "queue.sqlite")
    yield adapter
    adapter.close()
    close_work_boards()


def _swarm(orchestrator, *, concurrency=2):
    return orchestrator.create_swarm(
        project_id="leases", max_concurrency=concurrency,
        tasks=[SwarmTaskSpec(task_id="long", title="Long", prompt="work"),
               SwarmTaskSpec(task_id="after", title="After", prompt="continue", depends_on=("long",))],
    ).swarm_id


def _done(spec, output="done"):
    return SwarmTaskOutcome(task_id=spec.task_id, status="completed", output=output, cost_usd=1.0, tokens_used=10)


@pytest.mark.parametrize("held_up", [False, True])
def test_a_task_longer_than_its_lease_starts_once(adapter, held_up):
    orchestrator = DistributedSwarmOrchestrator(adapter=adapter)
    starts = []

    async def execute(spec, _ctx):
        starts.append(spec.task_id)
        if spec.task_id == "long":
            if held_up and starts == ["long"]:
                time.sleep(1.5 * LEASE_S)  # Nothing in this process can extend the lease meanwhile.
            await asyncio.sleep(1.5 * LEASE_S)
        return _done(spec)

    record = asyncio.run(orchestrator.run_swarm(_swarm(orchestrator), executor=execute, visibility_timeout_s=LEASE_S))
    assert starts == ["long", "after"]
    assert (record.status, record.spent_usd, record.total_tokens) == ("completed", 2.0, 20)
    assert adapter.queue_depth(orchestrator._queue_name(record.swarm_id))["total"] == 0


def test_one_refused_extension_does_not_end_the_lease(adapter, monkeypatch):
    """A busy Redis queue refuses an extension of a lease that is still held."""
    orchestrator = DistributedSwarmOrchestrator(adapter=adapter)
    extend, refused, starts = adapter.extend_lease, [], []

    def busy_once(queue, job_id, **options):
        if not refused:
            refused.append(job_id)
            return False
        return extend(queue, job_id, **options)

    monkeypatch.setattr(adapter, "extend_lease", busy_once)
    leases = []
    lease_next = adapter.lease_next

    def lease(*args, **options):
        job = lease_next(*args, **options)
        if job is not None:
            leases.append(job.job_id)
        return job

    monkeypatch.setattr(adapter, "lease_next", lease)

    async def execute(spec, _ctx):
        starts.append(spec.task_id)
        await asyncio.sleep(4 * LEASE_S if spec.task_id == "long" else 0)
        return _done(spec)

    asyncio.run(orchestrator.run_swarm(_swarm(orchestrator), executor=execute, visibility_timeout_s=3 * LEASE_S))
    assert refused and starts == ["long", "after"]
    assert len(leases) == len(set(leases)) == 2, "the lease lapsed after one refused extension"


@pytest.mark.parametrize("first_ends", ["never", "failed"])
def test_a_task_whose_lease_lapsed_is_taken_over_and_keeps_the_later_result(adapter, monkeypatch, first_ends):
    first, second = (DistributedSwarmOrchestrator(adapter=adapter) for _ in range(2))
    swarm_id = _swarm(first, concurrency=1)
    extend = adapter.extend_lease
    monkeypatch.setattr(adapter, "extend_lease", lambda queue, job_id, *, consumer, **options: (
        False if consumer.startswith("first") else extend(queue, job_id, consumer=consumer, **options)))
    told = []

    async def lost(spec, ctx):
        give_up = time.monotonic() + 2 * LEASE_S
        while not ctx["is_cancelled"]() and time.monotonic() < give_up:
            await asyncio.sleep(0.01)
        told.append(ctx["is_cancelled"]())
        return SwarmTaskOutcome(task_id=spec.task_id, status="failed", error="branch exists", cost_usd=0.5)

    async def takes_over(spec, _ctx):
        await asyncio.sleep(1.5 * LEASE_S if spec.task_id == "long" else 0)
        return _done(spec, "later attempt")

    async def run():
        one = asyncio.create_task(first.run_swarm(
            swarm_id, executor=lost, consumer="first", visibility_timeout_s=LEASE_S))
        while first.get_swarm(swarm_id).tasks["long"]["status"] != "running":
            await asyncio.sleep(0.01)
        if first_ends == "never":
            one.cancel()  # The Worker is gone.
        record = await second.run_swarm(swarm_id, executor=takes_over, consumer="second", visibility_timeout_s=LEASE_S)
        await asyncio.gather(one, return_exceptions=True)
        return record

    record = asyncio.run(run())
    assert record.status == "completed"
    assert record.tasks["long"]["output"] == record.tasks["after"]["output"] == "later attempt"
    # The superseded attempt is told to stop, and what it had cost still counts.
    # On a busy machine it can take the task again before the second comes, and lose it again.
    assert all(told) and bool(told) == (first_ends != "never")
    assert record.spent_usd == 2.0 + 0.5 * len(told)
