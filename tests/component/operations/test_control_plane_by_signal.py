"""The control plane sleeps on empty queues and starts work the moment a store announces it."""
from __future__ import annotations

import asyncio
import contextlib
import os
import subprocess
import sys
import threading
import time
from types import SimpleNamespace

import pytest

from openprogram.host._platform import changes
from openprogram.operations import pull_request_repair
from openprogram.operations.worker import control_plane_daemons, fleet
from openprogram.operations.worker.control_plane_daemons import ControlPlaneDaemons
from openprogram.operations.worker.fleet import WorkerRegistry
from openprogram.state import api_batches, forge_connections
from openprogram.state.api_files import get_api_file_store, reset_api_file_store
from openprogram.state.backend_adapter import LocalSQLiteStateAdapter, distributed_coordination_enabled

#: From the commit of the work to its start: far less than the five minutes to the next regular look.
STARTS_WITHIN = 2.0
QUEUES = sum(name.startswith("_look_") for name in vars(ControlPlaneDaemons))


@pytest.fixture(autouse=True)
def own_state(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(tmp_path / "data"))
    for name in ("OPENPROGRAM_DISTRIBUTED_CONTROL_PLANE", "OPENPROGRAM_SHARED_LIMITERS"):
        monkeypatch.delenv(name, raising=False)

    def reset():
        api_batches.reset_batch_job_store()
        reset_api_file_store()
        forge_connections.reset_forge_connection_store()
        fleet.reset_worker_registry()

    reset()
    yield
    reset()


@pytest.fixture
def adapter(tmp_path):
    made = LocalSQLiteStateAdapter(tmp_path / "state_adapter.db")
    yield made
    made.close()


@pytest.fixture
def plane(tmp_path, adapter):
    """The control plane over real stores; ``ran`` holds what began, by name, and when."""
    ran: dict[str, float] = {}

    async def batch(_item):
        ran.setdefault("batch", time.monotonic())
        return 200, {}

    registry = WorkerRegistry(adapter=adapter)
    registry.register("worker-test", capabilities=("batches",))
    registry.keep("worker-test")
    daemons = ControlPlaneDaemons(
        worker_id="worker-test", background_jobs=True, batch_store=api_batches.get_batch_job_store(),
        batch_executor_factory=lambda _rec: batch, fleet_registry=registry)
    yield SimpleNamespace(daemons=daemons, ran=ran)
    daemons.stop()


def settled(daemons, *, seconds=20.0):
    """Wait until every queue was looked into and all followers sleep."""
    deadline = time.monotonic() + seconds
    looks, since = -1, 0.0
    while looks < QUEUES or time.monotonic() - since < 0.3:
        assert time.monotonic() < deadline
        if daemons.looks != looks:
            looks, since = daemons.looks, time.monotonic()
        time.sleep(0.02)


@contextlib.contextmanager
def running(daemons):
    daemons.start()
    settled(daemons)
    try:
        yield
    finally:
        daemons.stop(timeout_s=5.0)


def started(ran, name, seconds=10.0):
    deadline = time.monotonic() + seconds
    while name not in ran:
        assert time.monotonic() < deadline, f"{name} did not start"
        time.sleep(0.005)
    return ran[name]


def add_batch():
    line = b'{"custom_id": "1", "method": "POST", "url": "/v1/chat/completions", "body": {"model": "m"}}\n'
    file = get_api_file_store().create_file(filename="b.jsonl", purpose="batch", content=line, workspace_id="default")
    return lambda: api_batches.get_batch_job_store().create_batch(
        input_file_id=file["id"], endpoint="/v1/chat/completions")


def test_empty_queues_cost_two_looks_in_five_minutes_and_write_nothing(plane, adapter, monkeypatch):
    monkeypatch.setattr(control_plane_daemons, "RESYNC_SECONDS", 1.0)  # five minutes, shortened
    written = []
    adapter._conn.set_trace_callback(lambda sql: written.append(sql))
    with running(plane.daemons):
        time.sleep(1.2)
        looks = plane.daemons.looks
    assert QUEUES <= looks <= 2 * QUEUES
    assert written == []


def test_added_work_starts_at_once(plane):
    add = add_batch()
    with running(plane.daemons):
        add()
        added = time.monotonic()
        assert started(plane.ran, "batch") - added < STARTS_WITHIN


def test_a_pull_request_under_repair_is_checked_each_time_it_is_due(plane, monkeypatch):
    checked = []
    monkeypatch.setattr(pull_request_repair, "check_all", lambda: checked.append(time.monotonic()) or 1)
    plane.daemons.forge_poll_interval_s = 0.5
    store = forge_connections.get_forge_connection_store()
    with running(plane.daemons):
        checked.clear()
        added = time.monotonic()
        store.upsert_pr_binding(installation_id=pull_request_repair.INSTALLATION_ID, provider="github_app",
                                repo_full_name="o/r", pr_number=7, branch="b")
        while len(checked) < 2:
            assert time.monotonic() - added < 10
            time.sleep(0.01)
    assert checked[0] - added < 0.5 + STARTS_WITHIN and 0.4 < checked[1] - checked[0] < 0.5 + STARTS_WITHIN


def test_work_that_is_due_later_is_looked_at_by_the_time_of_day(plane, monkeypatch):
    """The clock a wait goes by may stand still while the computer sleeps."""
    monkeypatch.setattr(control_plane_daemons, "SLICE_SECONDS", 0.1)
    slept = [0.0]
    now = time.time
    monkeypatch.setattr(control_plane_daemons.time, "time", lambda: now() + slept[0])
    add_batch()()
    assert api_batches.get_batch_job_store().claim_next_pending_batch(worker_id="ended", lease_ttl_s=3600)
    plane.daemons.start()
    deadline = time.monotonic() + 20
    while plane.daemons.looks < QUEUES + 2:
        assert time.monotonic() < deadline
        time.sleep(0.02)
    assert "batch" not in plane.ran
    slept[0] = 3601.0
    started(plane.ran, "batch")


def test_a_batch_that_waits_for_room_starts_when_one_ends(plane):
    release = threading.Event()
    began = []

    async def executor(_item):
        began.append(1)
        while len(began) == 1 and not release.is_set():
            await asyncio.sleep(0.01)
        return 200, {}

    plane.daemons._batch_executor_factory = lambda _rec: executor
    plane.daemons.max_concurrent_batches = 1
    with running(plane.daemons):
        for _ in range(2):
            add_batch()()
            time.sleep(0.4)
        assert len(began) == 1
        looks = plane.daemons.looks
        time.sleep(0.3)
        assert plane.daemons.looks == looks, "nothing looks again while there is no room"
        release.set()
        deadline = time.monotonic() + 10
        while len(began) < 2:
            assert time.monotonic() < deadline
            time.sleep(0.01)


def test_work_that_cannot_be_taken_is_not_asked_for_in_a_circle(plane, monkeypatch):
    monkeypatch.setattr(api_batches.get_batch_job_store(), "claim_next_pending_batch", lambda **_how: None)
    add_batch()()
    with running(plane.daemons):
        looks = plane.daemons.looks
        time.sleep(0.5)
        assert plane.daemons.looks == looks


@pytest.mark.parametrize("released", [True, False])
def test_a_round_does_not_wait_for_a_batch_and_a_drain_ends_it(plane, released):
    add_batch()()

    async def scenario():
        began, release = asyncio.Event(), asyncio.Event()

        async def executor(_item):
            began.set()
            await release.wait()
            return 200, {}

        plane.daemons._batch_executor_factory = lambda _rec: executor
        # The batch ends only when this test releases it, so a round that waited for it would not return.
        report = await asyncio.wait_for(plane.daemons.run_once(), timeout=30)
        await asyncio.wait_for(began.wait(), timeout=5)
        assert report.batches_executed == 1 and plane.daemons.active_jobs_count() == 1
        if released:
            release.set()
        assert await plane.daemons.drain_active_tasks(timeout_s=5.0 if released else 0.1) == 1
        assert plane.daemons.active_jobs_count() == 0 and not plane.daemons._inflight_batches

    asyncio.run(scenario())


# -- the fleet ---------------------------------------------------------------

def test_a_worker_alone_is_found_after_an_hour_without_a_heartbeat(adapter):
    now = [1000.0]
    registry = WorkerRegistry(adapter=adapter, clock=lambda: now[0])
    registry.register("worker-1", capabilities=("batches",))
    registry.keep("worker-1", active_jobs_fn=lambda: 3)
    written = []
    adapter._conn.set_trace_callback(lambda sql: written.append(sql))
    now[0] += 3600.0
    [found] = registry.list_workers()
    assert (found.worker_id, found.active_jobs, found.is_healthy(now[0])) == ("worker-1", 3, True)
    assert registry._hb_thread is None and written == []
    # Another process finds it by its process, which lives.
    assert [each.worker_id for each in WorkerRegistry(adapter=adapter).list_workers()] == ["worker-1"]


def test_a_worker_alone_is_healthy_after_its_computer_got_another_name(adapter, monkeypatch):
    """A network may name the computer; the Worker is the same."""
    registry = WorkerRegistry(adapter=adapter)
    registry.register("worker-1", capabilities=("batches",))
    registry.keep("worker-1")
    monkeypatch.setattr(fleet.socket, "gethostname", lambda: "named-by-another-network")
    assert [(each.worker_id, each.is_healthy()) for each in registry.list_workers()] == [("worker-1", True)]


def test_the_entry_of_a_worker_that_died_is_removed_at_the_next_start(adapter):
    ended = subprocess.Popen([sys.executable, "-c", ""])
    ended.wait()
    registry = WorkerRegistry(adapter=adapter)
    registry.register("worker-old", pid=ended.pid)
    registry.keep("worker-old")
    other = WorkerRegistry(adapter=adapter)
    assert other.list_workers() == []
    other.register("worker-new", pid=os.getpid())
    other.keep("worker-new")
    assert adapter.list_prefix("worker_fleet") == ["worker-new"]


def test_a_drain_ordered_by_another_process_holds_the_queues(plane, tmp_path):
    registry = plane.daemons._fleet_registry
    order = ("import sys\n"
             "from openprogram.operations.worker.fleet import WorkerRegistry\n"
             "from openprogram.state.backend_adapter import LocalSQLiteStateAdapter\n"
             "WorkerRegistry(adapter=LocalSQLiteStateAdapter(sys.argv[1])).heartbeat('worker-test', draining=sys.argv[2] == 'on')")

    def ordered(state):
        subprocess.run([sys.executable, "-c", order, str(tmp_path / "state_adapter.db"), state], check=True, timeout=60)

    def until(draining):
        # Nothing watches files in this test, so the question every two seconds finds it.
        deadline = time.monotonic() + 4.0
        while registry.get("worker-test").draining is not draining:
            assert time.monotonic() < deadline
            time.sleep(0.02)

    add = add_batch()
    with running(plane.daemons):
        ordered("on")
        until(True)
        add()
        time.sleep(0.4)
        assert "batch" not in plane.ran
        ordered("off")
        until(False)
        started(plane.ran, "batch")


def test_the_file_of_the_store_is_watched_for_a_drain(adapter, monkeypatch):
    watched = []
    monkeypatch.setattr(changes, "watch_database", lambda path, topic: watched.append((path, topic)))
    registry = WorkerRegistry(adapter=adapter)
    registry.register("worker-1")
    registry.keep("worker-1")
    assert watched == [(adapter.path, fleet.DRAIN_TOPIC)]


def test_workers_that_share_their_stores_keep_looking(plane, monkeypatch):
    monkeypatch.setenv("OPENPROGRAM_DISTRIBUTED_CONTROL_PLANE", "1")
    assert distributed_coordination_enabled()
    plane.daemons.interval_s = 0.1
    plane.daemons.start()
    deadline = time.monotonic() + 20
    while plane.daemons.looks < 4 * QUEUES:
        assert time.monotonic() < deadline
        time.sleep(0.02)
