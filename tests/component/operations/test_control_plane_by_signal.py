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
from openprogram.operations import audit_outbox
from openprogram.operations.worker import control_plane_daemons, fleet
from openprogram.operations.worker.control_plane_daemons import ControlPlaneDaemons
from openprogram.operations.worker.fleet import WorkerRegistry
from openprogram.runtime.conversation.peer_agents.swarm_orchestrator import (
    DistributedSwarmOrchestrator,
    SwarmTaskOutcome,
    SwarmTaskSpec,
)
from openprogram.runtime.events import webhooks
from openprogram.runtime.execution.store import ExecutionStore
from openprogram.runtime.execution.workflow_engine import (
    WorkflowDefinition,
    WorkflowEngine,
    WorkflowRegistry,
    WorkflowStateStore,
)
from openprogram.runtime.execution.workflows import StepDefinition
from openprogram.state import api_batches, forge_connections, work
from openprogram.state.api_files import get_api_file_store, reset_api_file_store
from openprogram.state.backend_adapter import LocalSQLiteStateAdapter, stores_shared

#: From the commit of the work to its start: far less than the time to the next regular look,
#: which is five seconds for a webhook and five minutes for the rest.
STARTS_WITHIN = 2.0
QUEUES = 7


@pytest.fixture(autouse=True)
def own_state(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(tmp_path / "data"))
    for name in ("OPENPROGRAM_STATE_BACKEND", "OPENPROGRAM_RELATIONAL_BACKEND",
                 "OPENPROGRAM_DISTRIBUTED_CONTROL_PLANE", "OPENPROGRAM_SHARED_LIMITERS"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(audit_outbox, "_DEFAULT_OUTBOX", None)

    def reset():
        api_batches.reset_batch_job_store()
        reset_api_file_store()
        forge_connections.reset_forge_connection_store()
        webhooks.reset_webhook_store()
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

    def begins(name):
        ran.setdefault(name, time.monotonic())

    async def step(_previous):
        begins("workflow")
        return {}

    async def swarm(spec, ctx):
        begins("swarm")
        return SwarmTaskOutcome(task_id=spec.task_id, status="completed", output="", worker_id=ctx["worker_id"])

    async def batch(_item):
        begins("batch")
        return 200, {}

    def sleeping(_given, runtime):
        async def nap(_previous):
            await runtime.sleep(0.5, key="nap")
            begins("timer")
            return {}

        return [StepDefinition(name="nap", fn=nap)]

    flows = WorkflowRegistry()
    flows.register(WorkflowDefinition(name="flow", steps_factory=lambda _i, _r: [StepDefinition(name="s", fn=step)]))
    flows.register(WorkflowDefinition(name="sleeper", steps_factory=sleeping))
    engine = WorkflowEngine(registry=flows, state_store=WorkflowStateStore(tmp_path / "workflows.db"),
                            execution_store=ExecutionStore(tmp_path / "executions"))
    engine._queue_adapter = lambda _given=None: adapter
    swarms = DistributedSwarmOrchestrator(adapter=adapter, state_dir=tmp_path / "boards")
    registry = WorkerRegistry(adapter=adapter)
    registry.register("worker-test", capabilities=("swarms",))
    registry.keep("worker-test")
    daemons = ControlPlaneDaemons(
        worker_id="worker-test", background_jobs=True, workflow_engine=engine, swarm_orchestrator=swarms,
        swarm_executor=swarm, batch_store=api_batches.get_batch_job_store(), batch_executor_factory=lambda _rec: batch,
        fleet_registry=registry)
    yield SimpleNamespace(daemons=daemons, engine=engine, swarms=swarms, ran=ran, begins=begins)
    daemons.stop()
    engine.close()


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


@pytest.mark.parametrize("name", ["workflow", "swarm", "batch", "audit", "forge"])
def test_added_work_starts_at_once(name, plane, monkeypatch):
    monkeypatch.setattr(webhooks.WebhookDispatcher, "enqueue_event", lambda _self, _event: plane.begins("audit"))
    if name == "forge":
        from openprogram.operations.forge_plane import ForgeControlPlaneService

        monkeypatch.setattr(ForgeControlPlaneService, "process_webhook_job",
                            lambda _self, _job, **_how: plane.begins("forge") or {"ok": True})
        store = forge_connections.get_forge_connection_store()
    add = {
        "workflow": lambda: plane.engine.enqueue_workflow("flow"),
        "swarm": lambda: plane.swarms.create_swarm(tasks=[SwarmTaskSpec(task_id="t", title="t", prompt="p")]),
        "batch": add_batch(),
        "audit": lambda: audit_outbox.get_audit_outbox_store().enqueue(
            event_id="e", event_type="audit.entry", event_ts=1.0, payload={}),
        "forge": lambda: store.enqueue_webhook_job(
            delivery_key="k", installation_id="i", provider="github_app", event_type="push"),
    }[name]
    with running(plane.daemons):
        add()
        added = time.monotonic()
        assert started(plane.ran, name) - added < STARTS_WITHIN


def test_a_timer_wakes_its_workflow_when_it_is_due(plane):
    with running(plane.daemons):
        began = time.monotonic()
        asyncio.run(plane.engine.start("sleeper", {}))
        assert 0.5 <= started(plane.ran, "timer") - began < 0.5 + STARTS_WITHIN


def test_a_sandbox_created_while_the_worker_runs_hibernates_when_its_idle_time_is_over(plane):
    from openprogram.operations.sandbox_hibernator import reset_sandbox_hibernator
    from openprogram.operations.sandbox_manager import get_sandbox_manager, reset_sandbox_manager

    reset_sandbox_manager()
    reset_sandbox_hibernator()
    try:
        with running(plane.daemons):
            made = get_sandbox_manager().create_sandbox(driver="local_cow", workspace_id="w", idle_hibernate_s=1.0)
            deadline = time.monotonic() + 10
            while get_sandbox_manager().get_sandbox(made["sandbox_id"])["status"] != "hibernated":
                assert time.monotonic() < deadline
                time.sleep(0.05)
    finally:
        reset_sandbox_manager()
        reset_sandbox_hibernator()


def test_a_webhook_is_delivered_at_once_and_its_retry_when_it_is_due(monkeypatch):
    store = webhooks.get_webhook_store()
    tried = []

    def deliver(_self, delivery_id, **_how):
        tried.append(time.monotonic())
        return store.record_attempt_outcome(delivery_id, ok=len(tried) > 1, backoff_base_s=0.5)

    monkeypatch.setattr(webhooks.WebhookDispatcher, "deliver_one", deliver)
    worker = webhooks.WebhookDeliveryWorker(store, webhooks.WebhookDispatcher(store), poll_interval_s=5.0)
    worker.start()
    try:
        time.sleep(0.3)
        assert worker.status()["cycles"] == 1
        store.enqueue_delivery(webhook_id="w", event_id="e", event_type="t", payload={})
        added = time.monotonic()
        while len(tried) < 2:
            assert time.monotonic() - added < 10
            time.sleep(0.01)
        assert tried[0] - added < STARTS_WITHIN and 0.4 < tried[1] - tried[0] < 0.5 + STARTS_WITHIN
        time.sleep(0.3)
        assert worker.status()["cycles"] <= 5
    finally:
        worker.stop()


def test_a_webhook_worker_that_failed_looks_again_soon(monkeypatch):
    store = webhooks.get_webhook_store()
    failed = []

    def locked(_self):
        failed.append(1)
        raise OSError("database is locked")

    monkeypatch.setattr(webhooks.WebhookDeliveryWorker, "run_once", locked)
    worker = webhooks.WebhookDeliveryWorker(store, webhooks.WebhookDispatcher(store), poll_interval_s=0.1)
    worker.start()
    try:
        deadline = time.monotonic() + 5
        while len(failed) < 3:
            assert time.monotonic() < deadline
            time.sleep(0.01)
    finally:
        worker.stop()


def test_work_that_is_due_later_is_looked_at_by_the_time_of_day(plane, monkeypatch):
    """The clock a wait goes by may stand still while the computer sleeps."""
    monkeypatch.setattr(control_plane_daemons, "SLICE_SECONDS", 0.1)
    slept = [0.0]
    now = time.time
    monkeypatch.setattr(control_plane_daemons.time, "time", lambda: now() + slept[0])
    monkeypatch.setattr(webhooks.WebhookDispatcher, "enqueue_event", lambda _self, _event: plane.begins("audit"))
    store = audit_outbox.get_audit_outbox_store()
    later = store.enqueue(event_id="e", event_type="audit.entry", event_ts=1.0, payload={})
    store._store.execute("UPDATE audit_siem_outbox SET next_attempt_at = ? WHERE outbox_id = ?", (now() + 3600, later))
    plane.daemons.start()
    deadline = time.monotonic() + 20
    while plane.daemons.looks < QUEUES + 2:
        assert time.monotonic() < deadline
        time.sleep(0.02)
    assert "audit" not in plane.ran
    slept[0] = 3601.0
    started(plane.ran, "audit")


def test_events_ask_the_store_for_subscriptions_once(monkeypatch):
    store = webhooks.get_webhook_store()
    asked = []
    listed = store.list_subscriptions
    monkeypatch.setattr(store, "list_subscriptions", lambda **how: (asked.append(1), listed(**how))[1])
    for _ in range(1000):
        assert store.subscriptions_for_events() == []
    assert len(asked) == 1
    made, _secret = store.create_subscription("https://example.com/hook")
    assert [each.webhook_id for each in store.subscriptions_for_events()] == [made.webhook_id]
    store.delete_subscription(made.webhook_id)
    assert store.subscriptions_for_events() == [] and len(asked) == 3


def test_a_swarm_that_waits_for_room_starts_when_one_ends(plane):
    release = threading.Event()
    began = []

    async def executor(spec, ctx):
        began.append(spec.task_id)
        while spec.task_id == "first" and not release.is_set():
            await asyncio.sleep(0.01)
        return SwarmTaskOutcome(task_id=spec.task_id, status="completed", output="", worker_id=ctx["worker_id"])

    plane.daemons._swarm_executor = executor
    plane.daemons.max_concurrent_swarms = 1
    with running(plane.daemons):
        for name in ("first", "second"):
            plane.swarms.create_swarm(tasks=[SwarmTaskSpec(task_id=name, title=name, prompt="p")])
            time.sleep(0.4)
        assert began == ["first"]
        looks = plane.daemons.looks
        time.sleep(0.3)
        assert plane.daemons.looks == looks, "nothing looks again while there is no room"
        release.set()
        deadline = time.monotonic() + 10
        while began != ["first", "second"]:
            assert time.monotonic() < deadline
            time.sleep(0.01)


def test_work_that_cannot_be_taken_is_not_asked_for_in_a_circle(plane, monkeypatch):
    monkeypatch.setattr(plane.daemons, "_should_accept_swarm_dispatch", lambda *_a, **_k: False)
    plane.swarms.create_swarm(tasks=[SwarmTaskSpec(task_id="t", title="t", prompt="p")])
    with running(plane.daemons):
        looks = plane.daemons.looks
        time.sleep(0.5)
        assert plane.daemons.looks == looks


# -- the fleet ---------------------------------------------------------------

def test_a_worker_alone_is_found_after_an_hour_without_a_heartbeat(adapter):
    now = [1000.0]
    registry = WorkerRegistry(adapter=adapter, clock=lambda: now[0])
    registry.register("worker-1", capabilities=("swarms",))
    registry.keep("worker-1", active_jobs_fn=lambda: 3)
    written = []
    adapter._conn.set_trace_callback(lambda sql: written.append(sql))
    now[0] += 3600.0
    found = registry.select_worker(capability="swarms")
    assert (found.worker_id, found.active_jobs, found.is_healthy(now[0])) == ("worker-1", 3, True)
    assert [each.worker_id for each in registry.list_workers()] == ["worker-1"]
    assert registry._hb_thread is None and written == []
    # Another process finds it by its process, which lives.
    assert [each.worker_id for each in WorkerRegistry(adapter=adapter).list_workers()] == ["worker-1"]


def test_a_worker_alone_takes_work_after_its_computer_got_another_name(adapter, monkeypatch):
    """A network may name the computer; the Worker is the same."""
    registry = WorkerRegistry(adapter=adapter)
    registry.register("worker-1", capabilities=("swarms",))
    registry.keep("worker-1")
    monkeypatch.setattr(fleet.socket, "gethostname", lambda: "named-by-another-network")
    assert registry.select_worker(capability="swarms").worker_id == "worker-1"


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

    with running(plane.daemons):
        ordered("on")
        until(True)
        plane.engine.enqueue_workflow("flow")
        time.sleep(0.4)
        assert "workflow" not in plane.ran
        ordered("off")
        until(False)
        started(plane.ran, "workflow")


def test_the_file_of_the_store_is_watched_for_a_drain(adapter, monkeypatch):
    watched = []
    monkeypatch.setattr(changes, "watch_database", lambda path, topic: watched.append((path, topic)))
    registry = WorkerRegistry(adapter=adapter)
    registry.register("worker-1")
    registry.keep("worker-1")
    assert watched == [(adapter.path, fleet.DRAIN_TOPIC)]


def test_workers_that_share_their_stores_keep_looking(plane, monkeypatch):
    monkeypatch.setenv("OPENPROGRAM_DISTRIBUTED_CONTROL_PLANE", "1")
    assert stores_shared()
    plane.daemons.interval_s = 0.1
    plane.daemons.start()
    deadline = time.monotonic() + 20
    while plane.daemons.looks < 4 * QUEUES:
        assert time.monotonic() < deadline
        time.sleep(0.02)
