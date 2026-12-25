"""Public Scheduler contracts, including stable Memory references."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import threading
import time
from types import SimpleNamespace

import pytest


@pytest.fixture
def scheduler_env(tmp_path, monkeypatch):
    import openprogram.state.paths as paths
    from openprogram.runtime.permissions import authority

    schedule = tmp_path / "scheduler" / "tasks.json"
    monkeypatch.setattr(paths, "get_state_dir", lambda: tmp_path / "state")
    authority._reset_owner_cache_for_tests()
    monkeypatch.setenv("OPENPROGRAM_SCHEDULER_PATH", str(schedule))
    return tmp_path, schedule


def test_scheduler_creates_once_recurring_and_monitor_tasks(scheduler_env):
    from openprogram.runtime.permissions.authority import local_owner_authority
    from openprogram.runtime.scheduler import service

    tmp_path, _schedule = scheduler_env
    once = service.create_task(
        title="Submit rebuttal",
        task_type="once",
        prompt="Remind me to submit the rebuttal.",
        run_at="2026-08-15T09:00:00+08:00",
        cwd=str(tmp_path),
        authority=local_owner_authority(),
    )
    recurring = service.create_task(
        title="Weekly review",
        task_type="recurring",
        prompt="Review this week's work.",
        cron="0 16 * * 5",
        cwd=str(tmp_path),
        authority=local_owner_authority(),
    )
    monitor = service.create_task(
        title="Follow-up monitor",
        task_type="monitor",
        prompt="Check whether the follow-up changed.",
        cron="0 9 * * 1-5",
        cwd=str(tmp_path),
        authority=local_owner_authority(),
    )

    assert once["type"] == "once" and "run_at" in once and "cron" not in once
    assert recurring["type"] == "recurring" and recurring["cron"] == "0 16 * * 5"
    assert monitor["type"] == "monitor" and monitor["cron"] == "0 9 * * 1-5"
    assert [row["title"] for row in service.list_tasks()] == [
        "Submit rebuttal",
        "Weekly review",
        "Follow-up monitor",
    ]


@pytest.mark.parametrize("cron", ["x x x x x", "60 24 32 13 8", "*/0 * * * *"])
def test_scheduler_rejects_cron_that_the_worker_cannot_execute(
    scheduler_env, cron,
):
    from openprogram.runtime.permissions.authority import local_owner_authority
    from openprogram.runtime.scheduler import service

    tmp_path, _schedule = scheduler_env
    with pytest.raises(ValueError, match="cron"):
        service.create_task(
            title="Invalid schedule",
            task_type="recurring",
            prompt="This must not be persisted.",
            cron=cron,
            cwd=str(tmp_path),
            authority=local_owner_authority(),
        )


def test_scheduler_default_path_is_profile_scoped(tmp_path, monkeypatch):
    import openprogram.state.paths as paths
    from openprogram.runtime.scheduler import store as task_store

    monkeypatch.delenv(task_store.DEFAULT_SCHEDULER_ENV, raising=False)
    monkeypatch.setattr(paths, "get_state_dir", lambda: tmp_path / "profile")
    assert task_store._resolve_path() == str(
        tmp_path / "profile" / "scheduler" / "tasks.json"
    )


def test_scheduler_resolves_memory_refs_at_execution_time(scheduler_env):
    from openprogram.state.memory import references, store

    _tmp_path, _schedule = scheduler_env
    topics = store.ensure() / "topics"
    (topics / "projects").mkdir(parents=True)
    (topics / "projects" / "memory.md").write_text(
        "# Memory\n\nUse the unified API.[^src-a] ^mem-project\n\n"
        "[^src-a]: Time: `2026-08-14`; Sources: [chat](/s/d1#m1)\n",
        encoding="utf-8",
    )
    ref = {"workspace_id": store.workspace_id(), "memory_id": "mem-project"}

    first = references.resolve([ref])
    assert first[0]["content"] == "Use the unified API."
    (topics / "projects" / "memory.md").write_text(
        "# Memory\n\nUse the Scheduler API.[^src-a] ^mem-project\n\n"
        "[^src-a]: Time: `2026-08-14`; Sources: [chat](/s/d1#m1)\n",
        encoding="utf-8",
    )
    second = references.resolve([ref])
    assert second[0]["content"] == "Use the Scheduler API."
    context = references.render_context([ref])
    assert "topics/projects/memory.md" in context
    assert "memory_get" in context
    assert "memory_update" in context
    assert "delete it only when no durable value remains" in context
    with pytest.raises(ValueError, match="workspace"):
        references.resolve([
            {"workspace_id": "w-deadbeef", "memory_id": "mem-project"}
        ])


def test_memory_refs_survive_topic_files_written_by_another_tool(scheduler_env):
    from openprogram.state.memory import references, store

    _tmp_path, _schedule = scheduler_env
    topics = store.ensure() / "topics"
    (topics / "own.md").write_text(
        "# Own\n\nUse the unified API.[^src-a] ^mem-own\n\n"
        "[^src-a]: Time: `2026-08-14`; Sources: [chat](/s/d1#m1)\n",
        encoding="utf-8",
    )
    # Before ``own.md`` by path: a plain note, and a copy of our block's ID.
    (topics / "a-note.md").write_text("# Note\n\nA plain paragraph.\n", encoding="utf-8")
    (topics / "b-copy.md").write_text("# Copy\n\nSomething else. ^mem-own\n", encoding="utf-8")

    rows = references.list_refs()
    assert [(row["memory_id"], row["topic_path"]) for row in rows] == [("mem-own", "own.md")]
    ref = {"workspace_id": store.workspace_id(), "memory_id": "mem-own"}
    assert references.resolve([ref])[0]["content"] == "Use the unified API."
    assert "topics/own.md: Use the unified API." in references.render_context([ref])
    with pytest.raises(ValueError, match="memory ref not found: mem-gone"):
        references.resolve([{**ref, "memory_id": "mem-gone"}])


def test_scheduler_context_keeps_every_ref_when_content_is_truncated(
    scheduler_env,
):
    from openprogram.state.memory import references, store

    _tmp_path, _schedule = scheduler_env
    topics = store.ensure() / "topics"
    long_content = "A" * 11_800
    (topics / "first.md").write_text(
        "# First\n\n"
        f"{long_content}[^e-first] ^mem-first\n\n"
        "[^e-first]: Time: `2026-08-14`; Sources: [chat](/s/d1#m1)\n",
        encoding="utf-8",
    )
    (topics / "second.md").write_text(
        "# Second\n\nSECOND RECORD[^e-second] ^mem-second\n\n"
        "[^e-second]: Time: `2026-08-14`; Sources: [chat](/s/d1#m1)\n",
        encoding="utf-8",
    )
    workspace_id = store.workspace_id()
    context = references.render_context([
        {"workspace_id": workspace_id, "memory_id": "mem-first"},
        {"workspace_id": workspace_id, "memory_id": "mem-second"},
    ])

    assert len(context) <= 12_000
    assert "[mem-first] topics/first.md" in context
    assert "[mem-second] topics/second.md" in context
    assert "SECOND RECORD" in context
    assert "[content truncated]" in context


def test_once_task_fires_only_once_and_recurring_task_keeps_running(
    scheduler_env, monkeypatch,
):
    from openprogram.runtime.permissions.authority import local_owner_authority
    from openprogram.runtime.scheduler import worker
    from openprogram.runtime.scheduler import service

    tmp_path, _schedule = scheduler_env
    once = service.create_task(
        title="One time",
        task_type="once",
        command="echo once",
        run_at="2026-08-14T10:00:00+00:00",
        cwd=str(tmp_path),
        authority=local_owner_authority(),
    )
    recurring = service.create_task(
        title="Hourly",
        task_type="recurring",
        command="echo hourly",
        cron="0 * * * *",
        cwd=str(tmp_path),
        authority=local_owner_authority(),
    )
    fired = []

    class Proc:
        pid = 7

    monkeypatch.setattr(
        worker,
        "_spawn",
        lambda entry, _log_dir: fired.append(entry["id"]) or Proc(),
    )
    state = {}
    now = datetime(2026, 8, 14, 10, 0, tzinfo=timezone.utc)
    assert worker._tick(state, now=now) == 2
    assert worker._tick(state, now=now) == 0
    assert worker._tick(state, now=datetime(2026, 8, 14, 11, 0, tzinfo=timezone.utc)) == 1
    assert fired == [once["id"], recurring["id"], recurring["id"]]


def test_worker_persists_each_claim_and_continues_after_spawn_failure(
    scheduler_env, monkeypatch,
):
    from openprogram.runtime.permissions.authority import local_owner_authority
    from openprogram.runtime.scheduler import worker
    from openprogram.runtime.scheduler import service

    tmp_path, _schedule = scheduler_env
    first = service.create_task(
        title="First",
        task_type="once",
        command="echo first",
        run_at="2026-08-14T10:00:00+00:00",
        cwd=str(tmp_path),
        authority=local_owner_authority(),
    )
    second = service.create_task(
        title="Second",
        task_type="once",
        command="echo second",
        run_at="2026-08-14T10:00:00+00:00",
        cwd=str(tmp_path),
        authority=local_owner_authority(),
    )

    class Proc:
        pid = 9

    def spawn(entry, _log_dir):
        if entry["id"] == first["id"]:
            raise RuntimeError("spawn failed")
        return Proc()

    monkeypatch.setattr(worker, "_spawn", spawn)
    state = {}
    now = datetime(2026, 8, 14, 10, 0, tzinfo=timezone.utc)
    assert worker._tick(state, now=now) == 1
    persisted = worker._load_state()
    assert first["id"] not in persisted
    assert persisted[second["id"]]["last_fired_minute"] == "2026-08-14T10:00"


def test_worker_loop_recovers_from_one_transient_tick_failure(scheduler_env, monkeypatch, caplog):
    """A failed tick is tried again at the next minute, then the loop sleeps
    until the next due entry."""
    from openprogram.runtime.scheduler import worker

    stop = threading.Event()
    tick_calls = []
    waits = []

    def tick(_state, *, reboot=False):
        tick_calls.append(reboot)
        if len(tick_calls) == 1:
            raise RuntimeError("transient tick")
        return 0

    def wait(due, stopped, slice_seconds):
        waits.append(due)
        if len(waits) == 2:
            stop.set()

    now = datetime(2026, 8, 14, 10, 0, 58).timestamp()
    monkeypatch.setattr(worker, "_load_state", lambda: {})
    monkeypatch.setattr(worker, "_tick", tick)
    monkeypatch.setattr(worker, "_wait", wait)
    monkeypatch.setattr(worker, "_watch_files", lambda: None)
    monkeypatch.setattr(worker, "time", SimpleNamespace(time=lambda: now))

    with caplog.at_level("WARNING", logger=worker.__name__):
        worker.run_forever(stop)

    assert tick_calls == [True, False]
    assert waits == [datetime(2026, 8, 14, 10, 1).timestamp(), None], "no entries: only a change wakes it"
    records = [record for record in caplog.records if record.name == worker.__name__]
    assert len(records) == 1
    assert records[0].getMessage() == "scheduler tick failed: RuntimeError: transient tick"
    assert records[0].exc_info is not None
    assert records[0].exc_info[0] is RuntimeError


def test_the_loop_sleeps_until_the_next_due_entry(scheduler_env):
    from openprogram.runtime.scheduler import worker

    now = datetime(2026, 8, 14, 10, 7, 30).timestamp()
    recurring = {"id": "r", "cron": "*/15 * * * *"}
    later = datetime(2026, 8, 14, 12, 0).astimezone()
    once = {"id": "o", "type": "once", "run_at": later.isoformat()}
    assert worker._next_due([recurring], {}, now) == datetime(2026, 8, 14, 10, 15).timestamp()
    assert worker._next_due([once], {}, now) == later.timestamp()
    assert worker._next_due([once], {"o": "2026-08-14T09:00"}, now) is None, "a fired one-time task is done"
    assert worker._next_due([{**recurring, "enabled": False}, {"id": "b", "cron": "@reboot"}], {}, now) is None
    assert worker._next_due([{"id": "y", "cron": "0 0 29 2 *"}], {}, now) == datetime(2028, 2, 29).timestamp()
    past = {"id": "p", "type": "once", "run_at": datetime(2026, 8, 14, 9, 0).astimezone().isoformat()}
    assert worker._next_due([past], {}, now) == datetime(2026, 8, 14, 10, 8).timestamp(), \
        "what a tick left undone is tried again a minute later, not at once"


def test_a_saved_task_file_wakes_the_waiting_loop(scheduler_env, monkeypatch):
    from openprogram.runtime.scheduler import store as task_store
    from openprogram.runtime.scheduler import worker

    monkeypatch.setattr(worker.changes, "file_events_available", lambda: True)
    worker._listener.wait(0)
    done = threading.Event()
    stop = threading.Event()
    thread = threading.Thread(target=lambda: (worker._wait(None, stop.is_set), done.set()), daemon=True)
    thread.start()
    assert not done.wait(0.3), "nothing due and nothing changed: it sleeps"
    task_store._save(task_store._resolve_path(), [])
    assert done.wait(2.0), "the save woke it"


def test_stopping_the_worker_ends_its_wait(scheduler_env, monkeypatch):
    from openprogram.runtime.scheduler import worker

    monkeypatch.setattr(worker.changes, "file_events_available", lambda: True)
    worker._listener.wait(0)
    stop = worker._Stop()
    done = threading.Event()
    threading.Thread(target=lambda: (worker._wait(None, stop.is_set), done.set()), daemon=True).start()
    stop.set()
    assert done.wait(2.0)


def test_worker_loop_does_not_swallow_base_exception(
    scheduler_env, monkeypatch,
):
    from openprogram.runtime.scheduler import worker

    monkeypatch.setattr(worker, "_load_state", lambda: {})

    def interrupt(_state, *, reboot=False):
        raise KeyboardInterrupt(f"interrupt reboot={reboot}")

    monkeypatch.setattr(worker, "_tick", interrupt)

    with pytest.raises(KeyboardInterrupt, match="interrupt reboot=True"):
        worker.run_forever(threading.Event())


def test_run_once_keeps_tick_fail_fast(scheduler_env, monkeypatch):
    from openprogram.runtime.scheduler import worker

    monkeypatch.setattr(worker, "_load_state", lambda: {})

    def fail(_state, **_kwargs):
        raise RuntimeError("once failed")

    monkeypatch.setattr(worker, "_tick", fail)

    with pytest.raises(RuntimeError, match="once failed"):
        worker.run_once()


def test_two_workers_claim_a_once_task_only_once(scheduler_env, monkeypatch):
    from openprogram.runtime.permissions.authority import local_owner_authority
    from openprogram.runtime.scheduler import worker
    from openprogram.runtime.scheduler import service

    tmp_path, _schedule = scheduler_env
    service.create_task(
        title="Claim once",
        task_type="once",
        command="echo once",
        run_at="2026-08-14T10:00:00+00:00",
        cwd=str(tmp_path),
        authority=local_owner_authority(),
    )

    class Proc:
        pid = 10

    spawned = []
    monkeypatch.setattr(
        worker,
        "_spawn",
        lambda entry, _log_dir: spawned.append(entry["id"]) or Proc(),
    )
    now = datetime(2026, 8, 14, 10, 0, tzinfo=timezone.utc)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _index: worker._tick({}, now=now), range(2)))
    assert sum(results) == 1
    assert len(spawned) == 1


def test_claim_write_failure_does_not_spawn_or_block_later_task(
    scheduler_env, monkeypatch,
):
    from openprogram.runtime.permissions.authority import local_owner_authority
    from openprogram.runtime.scheduler import worker
    from openprogram.runtime.scheduler import service

    tmp_path, _schedule = scheduler_env
    first = service.create_task(
        title="State failure",
        task_type="once",
        command="echo no",
        run_at="2026-08-14T10:00:00+00:00",
        cwd=str(tmp_path),
        authority=local_owner_authority(),
    )
    second = service.create_task(
        title="Still runs",
        task_type="once",
        command="echo yes",
        run_at="2026-08-14T10:00:00+00:00",
        cwd=str(tmp_path),
        authority=local_owner_authority(),
    )
    original_save = worker._save_state
    save_calls = 0

    def save(state):
        nonlocal save_calls
        save_calls += 1
        if save_calls == 1:
            raise OSError("disk unavailable")
        original_save(state)

    class Proc:
        pid = 11

    spawned = []
    monkeypatch.setattr(worker, "_save_state", save)
    monkeypatch.setattr(
        worker,
        "_spawn",
        lambda entry, _log_dir: spawned.append(entry["id"]) or Proc(),
    )
    now = datetime(2026, 8, 14, 10, 0, tzinfo=timezone.utc)
    assert worker._tick({}, now=now) == 1
    assert spawned == [second["id"]]
    assert first["id"] not in worker._load_state()


def test_scheduler_concurrent_creates_do_not_lose_tasks(scheduler_env, monkeypatch):
    from openprogram.runtime.permissions.authority import local_owner_authority
    from openprogram.runtime.scheduler import store as task_store
    from openprogram.runtime.scheduler import service

    tmp_path, _schedule = scheduler_env
    original_load = task_store._load

    def slow_load(path):
        rows = original_load(path)
        time.sleep(0.01)
        return rows

    monkeypatch.setattr(task_store, "_load", slow_load)

    def create(index):
        return service.create_task(
            title=f"Task {index}",
            task_type="recurring",
            prompt=f"Run task {index}",
            cron="0 * * * *",
            cwd=str(tmp_path),
            authority=local_owner_authority(),
        )

    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(create, range(8)))
    assert len(service.list_tasks()) == 8


def test_scheduler_rejects_unresolved_memory_refs_before_persisting(scheduler_env):
    from openprogram.runtime.permissions.authority import local_owner_authority
    from openprogram.state.memory import store
    from openprogram.runtime.scheduler import service

    tmp_path, _schedule = scheduler_env
    missing = {
        "workspace_id": store.workspace_id(),
        "memory_id": "mem-does-not-exist",
    }
    with pytest.raises(ValueError, match="not found"):
        service.create_task(
            title="Invalid MemoryRef",
            task_type="recurring",
            prompt="Use missing memory.",
            cron="0 * * * *",
            memory_refs=[missing],
            cwd=str(tmp_path),
            authority=local_owner_authority(),
        )
    assert service.list_tasks() == []


def test_scheduler_tool_names_and_authority_compatibility():
    from openprogram.runtime.permissions.tool_authority import capability_for_tool
    from openprogram.programs import agent_tools

    default_names = {tool.name for tool in agent_tools()}
    explicit_names = {tool.name for tool in agent_tools(names=["scheduler", "cron"])}
    assert "scheduler" in default_names
    assert explicit_names == {"scheduler", "cron"}
    for name in ("scheduler", "cron"):
        assert capability_for_tool(name, {"action": "create"}) == "schedule.create"
        assert capability_for_tool(name, {"action": "update"}) == "schedule.manage"
        assert capability_for_tool(name, {"action": "delete"}) == "schedule.manage"
        assert capability_for_tool(name, {"action": "list"}) == "fs.read"


def test_memory_status_contract_has_no_commitments(scheduler_env):
    from openprogram.state.memory import store
    from openprogram.state.memory.retrieval import inspect

    status = inspect.status(store.ensure())
    assert "commitments" not in status


def test_scheduler_rest_api_crud_omits_frozen_execution_spec(scheduler_env):
    from fastapi import FastAPI
    from openprogram.runtime.scheduler import service
    from openprogram.interfaces.server.routes.execution import scheduler as routes
    from tests.support.owner_client import owner_client

    tmp_path, _schedule = scheduler_env
    app = FastAPI()
    routes.register(app)
    client = owner_client(app)
    created = client.post("/api/scheduler/tasks", json={
        "title": "Daily brief",
        "type": "recurring",
        "prompt": "Summarize priorities.",
        "cron": "0 8 * * 1-5",
        "cwd": str(tmp_path),
    })
    assert created.status_code == 201, created.text
    task = created.json()
    assert "execution" not in task
    assert client.get("/api/scheduler/tasks").json()[0]["id"] == task["id"]
    detail = client.get(f"/api/scheduler/tasks/{task['id']}")
    assert detail.status_code == 200 and detail.json()["id"] == task["id"]
    assert "execution" not in detail.json()
    assert client.get("/api/scheduler/tasks/missing").status_code == 404
    paused = client.patch(
        f"/api/scheduler/tasks/{task['id']}", json={"enabled": False}
    )
    assert paused.status_code == 200 and paused.json()["enabled"] is False
    updated = client.patch(
        f"/api/scheduler/tasks/{task['id']}",
        json={"prompt": "Summarize current priorities.", "memory_refs": []},
    )
    assert updated.status_code == 200, updated.text
    assert updated.json()["prompt"] == "Summarize current priorities."
    assert "execution" not in updated.json()
    stored = service.get_task(task["id"])
    assert stored is not None
    assert stored["execution"]["prompt"] == "Summarize current priorities."
    assert stored["execution"]["signature"]
    assert client.delete(f"/api/scheduler/tasks/{task['id']}").status_code == 200
    assert client.get("/api/scheduler/tasks").json() == []


def test_scheduler_creates_a_task_without_memory_refs_while_memory_is_off(
    scheduler_env, monkeypatch,
):
    """A task that names no memory needs no memory access: the Agent's
    memory being off must not refuse it. Refs, when given, still are."""
    from openprogram.runtime.permissions.authority import local_owner_authority
    from openprogram.runtime.scheduler import service
    from openprogram.state.memory import policy, store

    def memory_off(**_kw):
        raise policy.MemoryPolicyError("Memory is off for this execution")

    monkeypatch.setattr(policy, "check", memory_off)
    tmp_path, _schedule = scheduler_env
    task = service.create_task(
        title="Echo once",
        task_type="once",
        command="echo hi",
        run_at="2026-08-15T09:00:00+08:00",
        cwd=str(tmp_path),
        authority=local_owner_authority(),
    )
    assert task["title"] == "Echo once"
    assert [row["title"] for row in service.list_tasks()] == ["Echo once"]
    with pytest.raises(policy.MemoryPolicyError):
        service.create_task(
            title="Uses memory",
            task_type="recurring",
            prompt="Use memory.",
            cron="0 * * * *",
            memory_refs=[{"workspace_id": store.workspace_id(), "memory_id": "m1"}],
            cwd=str(tmp_path),
            authority=local_owner_authority(),
        )


def test_deleting_a_task_is_logged_and_the_list_before_it_is_kept(scheduler_env, caplog):
    import logging
    from openprogram.runtime.scheduler import store as task_store
    from openprogram.runtime.permissions.authority import local_owner_authority
    from openprogram.runtime.scheduler import service

    tmp_path, schedule = scheduler_env
    task = service.create_task(
        title="Hourly stock check", task_type="recurring", prompt="Check the stock.",
        cron="0 * * * *", cwd=str(tmp_path), authority=local_owner_authority(),
    )
    with caplog.at_level(logging.INFO, logger="openprogram.runtime.scheduler.service"):
        assert service.delete_task(task["id"], by="the Scheduler API")
    assert f"scheduler task {task['id']}" in caplog.text
    assert "Hourly stock check" in caplog.text and "the Scheduler API" in caplog.text
    assert service.list_tasks() == []
    kept = task_store._load(str(schedule) + task_store.PREVIOUS_SUFFIX)
    assert [row["id"] for row in kept] == [task["id"]]


def test_a_fired_one_time_task_reports_what_became_of_it(scheduler_env):
    from openprogram.runtime.scheduler import service, task_runs, worker

    run_at = "2026-11-07T15:30:00+08:00"
    due = datetime.fromisoformat(run_at).timestamp()
    task = {"id": "once0001", "type": "once", "run_at": run_at, "enabled": True}
    assert service.once_result(task) is None, "it has not fired"
    assert service.once_result({**task, "type": "recurring"}) is None

    worker._save_state({"once0001": {"last_fired_minute": "2026-11-07T15:30"}})
    assert service.once_result(task) == {"status": None}, "a reminder records no run"

    task_runs.record("once0001", task_runs.FAILED, "earlier time", now=due - 60)
    assert service.once_result(task) == {"status": None}, "a run of an earlier time is not this one's"
    task_runs.record("once0001", task_runs.FAILED, "broke", now=due + 5)
    assert service.once_result(task) == {"status": "failed"}


@pytest.fixture
def waiting_command(scheduler_env, monkeypatch):
    """An every-minute command that runs until ``release`` is called."""
    from openprogram.host._platform.processes import kill_process_tree
    from openprogram.runtime.permissions.authority import local_owner_authority
    from openprogram.runtime.scheduler import service, worker

    tmp_path, _schedule = scheduler_env
    monkeypatch.setattr(worker, "_COMMANDS", {})
    done = tmp_path / "done"
    task = service.create_task(
        title="Backup", task_type="recurring", cron="* * * * *", cwd=str(tmp_path),
        command=f"echo started >> starts; while [ ! -f {done.name} ]; do sleep 0.05; done",
        authority=local_owner_authority(),
    )
    processes = []
    popen = worker.subprocess.Popen

    def start(*args, **kwargs):
        processes.append(popen(*args, **kwargs))
        return processes[-1]

    monkeypatch.setattr(worker, "subprocess", SimpleNamespace(
        Popen=start, STDOUT=worker.subprocess.STDOUT, DEVNULL=worker.subprocess.DEVNULL))

    def release():
        done.touch()
        for process in processes:
            process.wait(20)

    yield SimpleNamespace(task=task, processes=processes, release=release, done=done)
    for process in processes:
        if process.poll() is None:
            kill_process_tree(process.pid)
            process.wait(20)


def _skipped(task_id):
    from openprogram.runtime.scheduler import task_runs

    return [row for row in task_runs.recent(task_id) if row["status"] == task_runs.SKIPPED]


@pytest.mark.parametrize("restarted", [False, True])
def test_a_command_is_not_started_beside_its_previous_run(waiting_command, monkeypatch, restarted):
    from openprogram.runtime.scheduler import worker

    minute = lambda n: datetime(2026, 8, 14, 10, n)  # noqa: E731
    state = {}
    assert worker._tick(state, now=minute(0)) == 1
    if restarted:
        monkeypatch.setattr(worker, "_COMMANDS", {})  # A new Worker has only the file.
    for n in range(1, 4):
        assert worker._tick(state, now=minute(n)) == 0
    assert len(waiting_command.processes) == 1
    [skips] = _skipped(waiting_command.task["id"])  # Skips in a row share one row.
    assert skips["text"] == "the previous run had not finished"

    waiting_command.release()
    waiting_command.done.unlink()
    assert worker._tick(state, now=minute(4)) == 1
    assert len(waiting_command.processes) == 2


def test_a_webhook_call_and_a_tick_start_one_command(waiting_command):
    from openprogram.runtime.scheduler import service, worker

    entry = service.get_task(waiting_command.task["id"])
    together = threading.Barrier(4)

    def call(_n):
        together.wait(20)
        return worker.fire_event(entry, {"source": "webhook", "text": "{}"})

    with ThreadPoolExecutor(max_workers=4) as pool:
        started = list(pool.map(call, range(4)))
    assert len(waiting_command.processes) == 1
    assert started.count(worker.PREVIOUS_RUN_ACTIVE) == 3


@pytest.fixture
def workflow_task(scheduler_env, monkeypatch):
    """An every-minute task of a real workflow that waits for ``release``."""
    import asyncio

    from openprogram.runtime.execution import ExecutionStore
    from openprogram.runtime.execution.workflow_engine import (
        WorkflowDefinition, WorkflowEngine, WorkflowRegistry, WorkflowStateStore,
    )
    from openprogram.runtime.execution.workflows import StepDefinition
    from openprogram.runtime.permissions.authority import local_owner_authority
    from openprogram.runtime.scheduler import service, worker

    tmp_path, _schedule = scheduler_env
    release, outcome = threading.Event(), SimpleNamespace(error=None, started=0)

    async def wait(_payload):
        outcome.started += 1
        # Bounded, so that a tick that waits for the workflow fails the test.
        give_up = time.monotonic() + 5
        while not release.is_set() and time.monotonic() < give_up:
            await asyncio.sleep(0.01)
        if outcome.error:
            raise RuntimeError(outcome.error)
        return {"done": True}

    registry = WorkflowRegistry()
    registry.register(WorkflowDefinition(
        name="nightly", max_retries=0, steps_factory=lambda _data: [StepDefinition("wait", wait)]))
    engine = WorkflowEngine(registry=registry, state_store=WorkflowStateStore(tmp_path / "workflows.sqlite"),
                            execution_store=ExecutionStore(tmp_path / "executions.sqlite3"))
    monkeypatch.setattr("openprogram.runtime.execution.workflow_engine.get_workflow_engine", lambda: engine)
    monkeypatch.setattr(worker, "_RUNNING", {})
    task = service.create_task(
        title="Evaluation", task_type="recurring", workflow="nightly", cron="* * * * *", cwd=str(tmp_path),
        authority=local_owner_authority())

    def finish():
        release.set()
        for thread in list(worker._RUNNING.values()):
            thread.join(20)

    yield SimpleNamespace(task=task, engine=engine, finish=finish, outcome=outcome)
    finish()
    engine.close()


@pytest.mark.parametrize("error", [None, "no data"])
def test_a_scheduled_workflow_does_not_hold_up_the_other_tasks(workflow_task, scheduler_env, error):
    from openprogram.runtime.permissions.authority import local_owner_authority
    from openprogram.runtime.scheduler import service, task_runs, worker

    tmp_path, _schedule = scheduler_env
    service.create_task(title="Beside it", task_type="recurring", command="echo hi > beside", cron="* * * * *",
                        cwd=str(tmp_path), authority=local_owner_authority())
    state = {}
    task_id = workflow_task.task["id"]
    ticks = [worker._tick(state, now=datetime(2026, 8, 14, 10, n)) for n in (0, 1)]
    assert ticks[0] == 2
    assert task_runs.recent(task_id)[0]["status"] == task_runs.SKIPPED

    workflow_task.outcome.error = error
    workflow_task.finish()
    assert workflow_task.outcome.started == 1
    row = task_runs.recent(task_id)[0]
    assert row["status"] == (task_runs.FAILED if error else task_runs.RESULT)
    if error:
        assert error in row["text"]
    worker._tick(state, now=datetime(2026, 8, 14, 10, 2))
    workflow_task.finish()
    assert workflow_task.outcome.started == 2


def test_a_scheduled_workflow_stops_at_its_time_limit(workflow_task, monkeypatch):
    from openprogram.runtime.scheduler import task_runs, time_limits, worker

    monkeypatch.setattr(time_limits, "SCHEDULED_RUN_LIMIT_S", 1.5)  # Past the run's own record, on a busy machine too.
    assert worker.run_once() == 1  # Waits for it: the process ends after the tick.
    [row] = task_runs.recent(workflow_task.task["id"])
    assert (row["status"], row["text"]) == (task_runs.FAILED, time_limits.SCHEDULED_RUN_STOPPED)
    [run] = workflow_task.engine.list_runs()
    assert run.status == "cancelled"


def test_a_run_whose_process_is_killed_is_taken_up_without_waiting_for_a_look() -> None:
    import multiprocessing

    from openprogram.runtime.scheduler import worker

    context = multiprocessing.get_context("spawn")
    notices = context.Queue()
    process = context.Process(target=time.sleep, args=(600,))
    process.start()
    relay = worker._relay_delivery_notices(process, notices, poll_s=300)
    process.kill()
    relay.join(60)
    assert not relay.is_alive()
