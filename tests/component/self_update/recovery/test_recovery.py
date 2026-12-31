from __future__ import annotations

from dataclasses import replace
import os
import time
from types import SimpleNamespace

import pytest

from tests.component.agent import async_job_support as _async_job_support
from openprogram.operations.self_update import SelfUpdateStore, UpdatePhase, UpdateRequest
from openprogram.operations.self_update.control.recovery import dispatch_hot_update, recover_pending_updates
from openprogram.operations.self_update.control.recovery import SYSTEM_CHECKS
from openprogram.operations.self_update.verification.verifier_config import freeze_verifier_config
from openprogram.operations.self_update.verification.verifier_config import config_evidence

# Shared pytest fixtures, bound at module level so pytest collects them here.
store_fixture = _async_job_support.store_fixture


@pytest.fixture
def environment(tmp_path, monkeypatch, store_fixture):
    from openprogram.runtime.permissions import authority
    from openprogram.runtime.jobs.runner import JobRunner
    from openprogram.runtime.conversation.turn_runtime import TurnResult
    monkeypatch.setattr("openprogram.state.paths.get_state_dir", lambda: tmp_path / "profile")
    authority._reset_owner_cache_for_tests()
    monkeypatch.setattr("openprogram.runtime.conversation.model_tools.load_agent_profile", lambda _: {"id": "main", "system_prompt": "frozen"})
    monkeypatch.setattr("openprogram.runtime.conversation.model_tools.resolve_model", lambda *a: SimpleNamespace(provider="fake", id="fixed"))
    monkeypatch.setattr('openprogram.runtime.jobs.runner.shared._broadcast', lambda *a, **k: None)
    calls = []
    def execute(req):
        calls.append(vars(req))
        return TurnResult("inconclusive", "verify_u", "verify_a")
    monkeypatch.setattr("openprogram.runtime.conversation.turn_runtime.process_user_turn", execute)
    runner = JobRunner(max_workers=1)
    monkeypatch.setattr("openprogram.runtime.jobs.get_runner", lambda: runner)
    request = UpdateRequest(
        update_id="su_recover", session_id="p1", origin_turn_id="u1", origin_assistant_id="a1",
        agent_id="main", repo=str(tmp_path), worktree_id="wt", base_sha="1" * 40, candidate_sha="2" * 40,
        changed_paths=("feature.py",), pre_update_evidence=("test:pass",), goal="Fix behavior",
        assertions=("Expected behavior is observable",),
    )
    turn = SimpleNamespace(agent_id="main", profile_snapshot=None, model_override=None, **authority.local_owner_authority())
    config = freeze_verifier_config(request, turn)
    request = replace(request, pre_update_evidence=(*request.pre_update_evidence, config_evidence(config)))
    store = SelfUpdateStore()
    store.create(request, verifier_config=config)
    for phase in (UpdatePhase.BUILDING, UpdatePhase.TRIAL):
        store.transition(request.update_id, phase)
    def release(**changes):
        gate = dict(schema=1, candidate_sha=request.candidate_sha, attempt=1,
                    verified_at=time.time(), worker_pid=os.getpid(), checks={key: True for key in SYSTEM_CHECKS})
        gate.update(changes)
        store.record_detail(request.update_id, UpdatePhase.TRIAL, detail={
            "system_gate": gate, "trial": {"worker_pid": os.getpid(), "host_pid": os.getpid()},
        })
    yield store, runner, calls, request, release
    runner.shutdown()
    authority._reset_owner_cache_for_tests()


def test_dispatch_is_stable_and_uses_frozen_inputs(environment, monkeypatch):
    store, runner, calls, request, release = environment
    release()
    monkeypatch.setattr("openprogram.runtime.conversation.model_tools.load_agent_profile", lambda _: pytest.fail("mutable profile reloaded"))
    assert dispatch_hot_update(request.update_id) is True
    job_id = f"self-update:{request.update_id}:verify:1"
    assert runner.await_job(job_id, timeout=5) is not None
    assert dispatch_hot_update(request.update_id) is True
    assert len(calls) == 1
    assert calls[0]["source"] == "self_update_verify"
    assert calls[0]["model_override"] == "fake/fixed"
    assert calls[0]["profile_snapshot"]["system_prompt"] == "frozen"
    assert calls[0]["branch_from"] is None and calls[0]["advance_head"] is False
    assert calls[0]["spawn_caller"] == "a1"
    assert store.load(request.update_id).state.dispatch.job_id == job_id


@pytest.mark.parametrize("damage", ["symlink", "oversize", "fifo", "invalid_id", "unknown", "future", "conflict"])
def test_invalid_maintenance_never_admits_startup(environment, monkeypatch, damage):
    store, runner, calls, request, release = environment
    release()
    path = store.root / "maintenance.json"
    marker = {"schema": 1, "update_id": request.update_id, "entered_at": time.time()}
    if damage != "conflict":
        store.transition(request.update_id, UpdatePhase.ABORTED)
    if damage == "symlink":
        path.symlink_to(store.root / "missing")
    elif damage == "oversize":
        path.write_text(" " * 2_097_153)
    elif damage == "fifo":
        if not hasattr(os, "mkfifo"):
            pytest.skip("a folder of Windows holds no pipe")
        os.mkfifo(path, 0o600)
    else:
        if damage in {"unknown", "conflict"}:
            marker["update_id"] = "su_unknown"
        elif damage == "invalid_id":
            marker["update_id"] = "../escape"
        elif damage == "future":
            marker["entered_at"] += 3600
        store._write_json(path, marker)
    monkeypatch.setattr("openprogram.operations.self_update.control.switch.launch", lambda *_a, **_k: pytest.fail("must not launch"))
    assert recover_pending_updates() is False
    assert path.exists() or path.is_symlink()
    assert runner.list_jobs("p1") == [] and calls == []


@pytest.mark.parametrize("gate_changes", [
    {"checks": {}}, {"candidate_sha": "3" * 40}, {"attempt": 2},
    {"verified_at": 0}, {"worker_pid": -1},
])
def test_failed_or_stale_system_gate_never_dispatches(environment, gate_changes):
    store, runner, calls, request, release = environment
    release(**gate_changes)
    with pytest.raises(ValueError):
        dispatch_hot_update(request.update_id)
    assert calls == [] and runner.list_jobs("p1") == []


def test_missing_gate_fails_closed(environment):
    store, runner, calls, request, _ = environment
    with pytest.raises(ValueError):
        dispatch_hot_update(request.update_id)
    assert calls == []


def test_expired_claim_recovers_same_job_id(environment):
    store, runner, calls, request, release = environment
    release()
    claim = store.claim_verifier(request.update_id, owner="dead-worker", lease_seconds=1, now=time.time() - 10)
    assert dispatch_hot_update(request.update_id) is True
    runner.await_job(claim.job_id, timeout=5)
    assert len(calls) == 1
    assert store.load(request.update_id).state.dispatch.generation == 2


def test_terminal_orphan_job_is_not_reexecuted(environment):
    from openprogram.runtime.jobs.store import save_job
    from openprogram.runtime.jobs.types import Job, JobStatus
    store, runner, calls, request, release = environment
    release()
    job_id = f"self-update:{request.update_id}:verify:1"
    # The runner's orphan reconciliation leaves a durable errored Job.
    save_job("p1", Job(id=job_id, parent_session_id="p1", prompt="verify", agent_id="main",
                      source="self_update_verify", status=JobStatus.ERRORED, error="orphaned"))
    assert dispatch_hot_update(request.update_id) is True
    assert calls == []


@pytest.mark.parametrize("gate", ["missing", "old_worker", "ended", "valid"])
def test_persisted_queue_checks_gate_before_model_execution(environment, monkeypatch, gate):
    from openprogram.runtime.jobs.runner import JobRunner
    from openprogram.runtime.jobs.types import JobStatus
    from openprogram.operations.self_update.verification.verifier_config import load_verifier_config
    from openprogram.operations.self_update.verification.verifier_config import verifier_prompt

    store, runner, calls, request, release = environment
    if gate != "missing":
        release(**({"worker_pid": -1} if gate == "old_worker" else {}))
    claim = store.claim_verifier(request.update_id, owner=f"worker:{os.getpid()}", lease_seconds=15)
    record = store.load(request.update_id)
    config = load_verifier_config(store, record)
    runner.spawn_job(
        job_id=claim.job_id, session_id="p1", prompt=verifier_prompt(record), agent_id="main",
        source="self_update_verify", context_mode="clean", spawn_caller="a1", advance_head=False,
        wait=True, defer_dispatch=True, creates_agent=False,
        **{key: config[key] for key in (
            "profile_snapshot", "model_override", "tools_override", "response_format", "authority",
        )},
    )
    runner.shutdown()
    # Simulate process loss after durable ready publication, before pickup.
    with runner._governor.ledger.run_tables().transaction() as conn:
        conn.update("job_admissions", {"dispatch_ready": 1}, job_id=claim.job_id)
    if gate == "ended":
        store.transition(request.update_id, UpdatePhase.ABORTED)
    recovered = JobRunner(max_workers=1, governor=runner._governor)
    monkeypatch.setattr("openprogram.runtime.jobs.get_runner", lambda: recovered)
    try:
        # No startup hook has run: JobRunner alone recovers persisted work.
        result = recovered.await_job(claim.job_id, timeout=5)
        assert result is not None
        if gate == "valid":
            assert result.status is JobStatus.COMPLETED, result.error
            assert len(calls) == 1
        else:
            assert result.status is JobStatus.ERRORED, result.error
            assert calls == []
        recover_pending_updates()
        assert len(recovered.list_jobs("p1")) == 1  # Never retry a rejected Job.
    finally:
        recovered.shutdown()


def test_tampered_snapshot_fails_before_claim(environment):
    store, runner, calls, request, release = environment
    release()
    path = store.root / request.update_id / "verifier-config.json"
    path.write_text(path.read_text().replace("frozen", "tampered"))
    with pytest.raises(ValueError):
        dispatch_hot_update(request.update_id)
    assert store.load(request.update_id).state.dispatch is None
    assert calls == []


def test_concurrent_dispatch_submits_only_one_job(environment):
    from concurrent.futures import ThreadPoolExecutor
    store, runner, calls, request, release = environment
    release()
    with ThreadPoolExecutor(max_workers=2) as pool:
        assert list(pool.map(lambda _: dispatch_hot_update(request.update_id), range(2))) == [True, True]
    runner.await_job(f"self-update:{request.update_id}:verify:1", timeout=5)
    assert len(calls) == 1 and len(runner.list_jobs("p1")) == 1


def test_owner_change_prevents_dispatch(environment, monkeypatch):
    store, runner, calls, request, release = environment
    release()
    monkeypatch.setattr("openprogram.runtime.permissions.authority.owner_principal_id", lambda: "different-owner")
    with pytest.raises(ValueError):
        dispatch_hot_update(request.update_id)
    assert calls == []


def test_an_unavailable_model_admits_nothing(environment, monkeypatch):
    store, runner, calls, request, release = environment
    release()
    def unavailable(*_):
        raise ValueError("requested model unavailable")
    monkeypatch.setattr("openprogram.runtime.conversation.model_tools.resolve_model", unavailable)
    with pytest.raises(ValueError):
        dispatch_hot_update(request.update_id)
    assert store.load(request.update_id).state.dispatch is None
    assert calls == []


def test_an_update_that_ends_after_the_claim_admits_nothing(environment, monkeypatch):
    store, runner, calls, request, release = environment
    release()
    original = SelfUpdateStore.claim_verifier
    def claim_then_end(self, *args, **kwargs):
        claim = original(self, *args, **kwargs)
        self.transition(request.update_id, UpdatePhase.ABORTED)
        return claim
    monkeypatch.setattr(SelfUpdateStore, "claim_verifier", claim_then_end)
    with pytest.raises(ValueError, match="no longer in its trial"):
        dispatch_hot_update(request.update_id)
    assert calls == [] and runner.list_jobs("p1") == []


@pytest.mark.parametrize("marked", [False, True])
@pytest.mark.parametrize("ended", [False, True])
def test_an_update_no_controller_owns_does_not_hold_up_the_start(environment, monkeypatch, marked, ended):
    store, runner, calls, request, _ = environment
    monkeypatch.setattr("openprogram.operations.self_update.control.switch.launch", lambda *_a, **_k: pytest.fail("must not launch"))
    if ended:
        store.transition(request.update_id, UpdatePhase.ABORTED)
    if marked:
        store._write_json(store.root / "maintenance.json", {
            "schema": 1, "update_id": request.update_id, "entered_at": time.time(),
        })
    assert recover_pending_updates() is True
    assert store.load(request.update_id).state.phase is UpdatePhase.ABORTED
    assert store.load_active() is None and not (store.root / "maintenance.json").exists()
    assert calls == [] and runner.list_jobs("p1") == []
