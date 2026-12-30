"""Component tests for real JobRunner event-driven ``wait_agents``, canonical steer/cancel, and import hygiene."""
from __future__ import annotations

import asyncio
from contextvars import copy_context
import subprocess
import sys
import threading
import time
from typing import Any

from openprogram.programs.tools.agents.agent.job_output.job_output import (
    _wait_agents_impl,
)
from openprogram.runtime.jobs.runner.service import JobRunner
from openprogram.runtime.jobs.types import Job, JobStatus


class _ThreadedFakeRunner:
    """In-memory runner using JobRunner's real event-barrier methods across threads."""

    await_jobs = JobRunner.await_jobs
    await_jobs_async = JobRunner.await_jobs_async
    subscribe_job_events = JobRunner.subscribe_job_events
    _notify_job_waiters = JobRunner._notify_job_waiters

    def __init__(self, jobs: dict[str, Job]) -> None:
        self._lock = threading.Lock()
        self._shutdown_event = threading.Event()
        self._terminal_waiters: dict[int, tuple[frozenset[str] | None, Any]] = {}
        self._terminal_waiter_seq = 0
        self.jobs = dict(jobs)
        self.get_job_calls: list[str] = []

    def get_job(self, job_id: str) -> Job | None:
        with self._lock:
            self.get_job_calls.append(job_id)
            return self.jobs.get(job_id)

    def stopped_execution(self, _job_id: str) -> Any:
        return None

    def _local_owner_will_project_completed(self, _job_id: str) -> bool:
        return False

    def complete(self, job_id: str, *, result_text: str = "done") -> None:
        with self._lock:
            job = self.jobs[job_id]
            job.status = JobStatus.COMPLETED
            job.result_text = result_text
            job.completed_at = time.time()
        self._notify_job_waiters(job_id)


def _running_job(job_id: str) -> Job:
    return Job(
        id=job_id,
        parent_session_id="s1",
        prompt=f"task {job_id}",
        agent_id="main",
        label=job_id,
        status=JobStatus.RUNNING,
        wait=False,
        started_at=time.time(),
    )


def test_wait_agents_wakes_immediately_on_canonical_execution_steer_and_cancel(tmp_path, monkeypatch):
    """Real ExecutionStore STEER and CANCEL commands fire wakeups.fire_execution and wake wait_agents."""
    from openprogram.runtime.execution.attempts import AttemptStore
    from openprogram.runtime.execution.model import CapabilitySet, CommandKind
    from openprogram.runtime.execution.store import ExecutionStore

    monkeypatch.setattr(
        "openprogram.programs.tools.agents.agent._ownership.check_job_ownership",
        lambda _jid, _tool: None,
    )
    exec_store = ExecutionStore(tmp_path / "executions.db")
    monkeypatch.setattr("openprogram.runtime.execution.default_store", lambda: exec_store)

    def _make_running_exec(exec_id: str):
        rev = exec_store.create_revision(
            revision_id=f"rev-{exec_id}", manifest={"kind": "turn", "exec_id": exec_id},
        )
        ex = exec_store.admit_execution(
            execution_id=exec_id,
            session_id="s1",
            revision_id=rev.revision_id,
            input_ref=f"turn:{exec_id}",
            input_hash=f"h-{exec_id}",
            entrypoint="test:driver",
            trusted_actor={"speaker_kind": "owner"},
            config_snapshot_ref=f"cfg:{exec_id}",
            user_message_id=f"u-{exec_id}",
            assistant_message_id=f"a-{exec_id}",
            run_id=f"run-{exec_id}",
            capabilities=CapabilitySet(steer=True),
        )
        attempts = AttemptStore(exec_store)
        leased, reserved = attempts.lease(
            ex.execution_id, expected_version=ex.status_version, owner_id="owner-1",
        )
        _active, running = attempts.activate(
            leased.attempt_id,
            generation=leased.generation,
            expected_execution_version=reserved.status_version,
        )
        return running

    # 1) Canonical STEER wakes immediately across threads
    running_steer = _make_running_exec("exec_steer_1")
    runner = _ThreadedFakeRunner({"j_bg": _running_job("j_bg")})

    async def _run_steer():
        def _send_steer():
            time.sleep(0.03)
            exec_store.accept_command(
                command_id="steer-1",
                execution_id=running_steer.execution_id,
                expected_version=running_steer.status_version,
                kind=CommandKind.STEER,
                payload={"message": "change direction"},
                actor={"speaker_kind": "owner"},
            )

        t = threading.Thread(target=_send_steer, daemon=True)
        t.start()
        t0 = time.monotonic()
        res = await _wait_agents_impl(
            ids=["j_bg"],
            timeout_ms=5_000,
            execution_id=running_steer.execution_id,
            runner=runner,
        )
        elapsed = time.monotonic() - t0
        t.join(timeout=2.0)
        return res, elapsed

    res_steer, elapsed_steer = asyncio.run(_run_steer())
    assert elapsed_steer < 1.5, f"canonical steer wakeup took too long: {elapsed_steer:.3f}s"
    assert res_steer.details["wake_reason"] == "steer"
    assert [i["job_id"] for i in res_steer.details["still_running"]] == ["j_bg"]

    # 2) Canonical CANCEL wakes immediately across threads
    running_cancel = _make_running_exec("exec_cancel_1")

    async def _run_cancel():
        def _send_cancel():
            time.sleep(0.03)
            exec_store.accept_cancel(
                command_id="cancel-1",
                execution_id=running_cancel.execution_id,
                actor={"speaker_kind": "owner"},
                reason_code="cancel.user",
            )

        t = threading.Thread(target=_send_cancel, daemon=True)
        t.start()
        t0 = time.monotonic()
        res = await _wait_agents_impl(
            ids=["j_bg"],
            timeout_ms=5_000,
            execution_id=running_cancel.execution_id,
            runner=runner,
        )
        elapsed = time.monotonic() - t0
        t.join(timeout=2.0)
        return res, elapsed

    res_cancel, elapsed_cancel = asyncio.run(_run_cancel())
    assert elapsed_cancel < 1.5, f"canonical cancel wakeup took too long: {elapsed_cancel:.3f}s"
    assert res_cancel.details["wake_reason"] == "cancelled"
    assert [i["job_id"] for i in res_cancel.details["still_running"]] == ["j_bg"]


def test_sync_await_jobs_wakes_across_threads_with_zero_polling(monkeypatch):
    """Synchronous JobRunner.await_jobs wakes immediately via threading.Event with zero time.sleep."""
    runner = _ThreadedFakeRunner({"j_sync": _running_job("j_sync")})
    timer = threading.Timer(0.04, lambda: runner.complete("j_sync", result_text="sync ok"))
    timer.start()
    try:
        monkeypatch.setattr(
            time, "sleep",
            lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("busy polling via time.sleep")),
        )
        t0 = time.monotonic()
        out = runner.await_jobs(["j_sync"], timeout=5.0)
        elapsed = time.monotonic() - t0
    finally:
        timer.cancel()
    assert elapsed < 1.5
    assert out["wake_reason"] == "all_completed"
    assert [j.id for j in out["completed"]] == ["j_sync"]
    assert len(runner.get_job_calls) <= 2


def test_wait_agents_real_job_runner_end_to_end(tmp_path, monkeypatch):
    """End-to-end component test with real SessionStore + JobRunner + background agent spawns."""
    from openprogram.runtime.conversation import turn_runtime as disp
    from openprogram.runtime.jobs import runner as runner_mod
    from openprogram.state import store as store_mod
    from openprogram.state.store.session.session_store import SessionStore

    runner_mod.shutdown_runner()
    monkeypatch.setattr("openprogram.state.paths.get_run_state_path", lambda: tmp_path / "executions.db")
    monkeypatch.setattr("openprogram.host.worker.lock.is_held_by", lambda _pid: True, raising=False)
    store = SessionStore(tmp_path / "sessions-git")
    monkeypatch.setattr(store_mod, "default_store", lambda: store)
    monkeypatch.setattr("openprogram.state.store.session.session_store.default_store", lambda: store)
    store.create_session("p1", "main", title="parent")
    store.append_message("p1", {"id": "u1", "role": "user", "content": "hi", "timestamp": 0, "predecessor": None})
    store.append_message("p1", {"id": "a1", "role": "assistant", "content": "ok", "timestamp": 0, "predecessor": "u1"})

    gate_slow = threading.Event()

    class _TurnRes:
        def __init__(self, text: str, uid: str, aid: str) -> None:
            self.final_text = text
            self.user_msg_id = uid
            self.assistant_msg_id = aid
            self.tool_calls: list[Any] = []
            self.usage: dict[str, Any] = {}
            self.duration_ms = 1
            self.failed = False
            self.error = None

    def _fake_turn(req, *, on_event=None, cancel_event=None):
        is_slow = "slow" in req.user_text
        if is_slow:
            gate_slow.wait(timeout=5.0)
        uid = req.user_msg_id or f"u_{'slow' if is_slow else 'fast'}"
        aid = f"{uid}_reply"
        store.spawn_branch(
            req.session_id,
            req.spawn_caller or "a1",
            source=req.source,
            node_id=uid,
            prompt=req.user_text,
            created_at=0,
            register_head=False,
        )
        store.append_message(
            req.session_id,
            {
                "id": aid,
                "role": "assistant",
                "content": f"reply:{req.user_text}",
                "timestamp": 0,
                "predecessor": uid,
                "agent_id": req.agent_id,
            },
        )
        return _TurnRes(f"reply:{req.user_text}", uid, aid)

    monkeypatch.setattr(disp, "process_user_turn", _fake_turn)
    try:
        from openprogram.programs.tools.agents.agent.agent.agent import _agent_impl
        from openprogram.runtime.execution.run_control.binding import _current_session_id
        from openprogram.state.store import _current_turn_id

        def _spawn_bg(prompt: str, desc: str) -> str:
            t1 = _current_session_id.set("p1")
            t2 = _current_turn_id.set("a1")
            try:
                out = _agent_impl(
                    prompt=prompt,
                    description=desc,
                    run_in_background=True,
                    isolation="none",
                )
            finally:
                _current_session_id.reset(t1)
                _current_turn_id.reset(t2)
            assert out.startswith("[agent started in background] execution_id="), out
            return out.split("execution_id=", 1)[1].split()[0]

        fast_id = copy_context().run(_spawn_bg, "fast job", "fast-worker")
        slow_id = copy_context().run(_spawn_bg, "slow job", "slow-worker")

        async def _wait_first_and_then_all():
            first = await _wait_agents_impl(
                ids=[fast_id, slow_id],
                timeout_ms=10_000,
                wait_all=False,
                session_id="p1",
            )
            assert first.details["wake_reason"] == "completed"
            assert [i["job_id"] for i in first.details["completed"]] == [fast_id]
            assert "reply:fast job" in first.content[0].text
            assert [i["job_id"] for i in first.details["still_running"]] == [slow_id]

            unblock = threading.Timer(0.03, gate_slow.set)
            unblock.start()
            try:
                both = await _wait_agents_impl(
                    ids=[fast_id, slow_id],
                    timeout_ms=10_000,
                    wait_all=True,
                    session_id="p1",
                )
            finally:
                unblock.cancel()
            return both

        both = asyncio.run(_wait_first_and_then_all())
        assert both.details["wake_reason"] == "all_completed"
        assert {i["job_id"] for i in both.details["completed"]} == {fast_id, slow_id}
        assert both.details["still_running"] == []
    finally:
        gate_slow.set()
        runner_mod.shutdown_runner()


def test_pending_job_cancel_wakes_wait_agents_immediately(tmp_path, monkeypatch):
    """Cancelling a pending/queued job (future=None) pops local tracking BEFORE waking wait_agents."""
    from openprogram.runtime.jobs import get_runner, runner as runner_mod
    from openprogram.state import store as store_mod
    from openprogram.state.store.session.session_store import SessionStore

    runner_mod.shutdown_runner()
    monkeypatch.setattr("openprogram.state.paths.get_run_state_path", lambda: tmp_path / "executions.db")
    monkeypatch.setattr("openprogram.host.worker.lock.is_held_by", lambda _pid: False, raising=False)
    store = SessionStore(tmp_path / "sessions-git")
    monkeypatch.setattr(store_mod, "default_store", lambda: store)
    monkeypatch.setattr("openprogram.state.store.session.session_store.default_store", lambda: store)
    store.create_session("p1", "main", title="parent")
    store.append_message("p1", {"id": "u1", "role": "user", "content": "hi", "timestamp": 0, "predecessor": None})
    store.append_message("p1", {"id": "a1", "role": "assistant", "content": "ok", "timestamp": 0, "predecessor": "u1"})

    try:
        runner = get_runner()
        # With worker lock unheld, spawn_job keeps the job QUEUED in _jobs/_done_events with future=None.
        jid = runner.spawn_job("p1", "queued task", "main", wait=False, caller_msg_id="a1")
        assert runner._local_owner_will_project_completed(jid) is True

        async def _run():
            def _cancel_soon():
                time.sleep(0.03)
                runner.cancel_execution(jid, reason="stopped while queued")

            t = threading.Thread(target=_cancel_soon, daemon=True)
            t.start()
            t0 = time.monotonic()
            res = await _wait_agents_impl(
                ids=[jid],
                timeout_ms=5_000,
                wait_all=True,
                session_id="p1",
                runner=runner,
            )
            elapsed = time.monotonic() - t0
            t.join(timeout=2.0)
            return res, elapsed

        res, elapsed = asyncio.run(_run())
        assert elapsed < 1.5, f"pending-job cancel missed wakeup (took {elapsed:.3f}s)"
        assert res.details["wake_reason"] == "all_completed"
        assert [i["job_id"] for i in res.details["completed"]] == [jid]
        assert res.details["completed"][0]["status"] == "cancelled"
        assert res.details["still_running"] == []
    finally:
        runner_mod.shutdown_runner()


def test_startup_import_hygiene_keeps_builtin_agents_lazy():
    """Importing openprogram.programs keeps builtin_agents lazy and adds zero new modules at startup."""
    code = (
        "import sys\n"
        "import openprogram.programs\n"
        "assert 'openprogram.runtime.agent_registry.builtin_agents' not in sys.modules\n"
        "assert 'wait_agents' in openprogram.programs.DEFERRED_DEFAULT_TOOLS\n"
        "assert 'wait_agents' not in openprogram.programs.RESIDENT_TOOLS\n"
    )
    subprocess.run([sys.executable, "-c", code], check=True, timeout=60)
