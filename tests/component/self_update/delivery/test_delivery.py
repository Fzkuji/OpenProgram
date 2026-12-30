"""Deterministic update results through the existing worker JobRunner."""
from dataclasses import replace

import pytest

from tests.component.agent import async_job_support as _async_job_support
from tests.unit.self_update.test_store import _request

# Shared pytest fixtures, bound at module level so pytest collects them here.
store_fixture = _async_job_support.store_fixture


def test_runner_delivers_terminal_result_without_verifier(store_fixture, tmp_path, monkeypatch):
    from openprogram.state import paths
    from openprogram.runtime.jobs.runner import JobRunner
    from openprogram.operations.self_update import SelfUpdateStore, UpdatePhase
    from openprogram.state.store import SessionStore

    monkeypatch.setattr(paths, "get_state_dir", lambda: tmp_path / "profile")
    monkeypatch.setattr('openprogram.runtime.jobs.runner.shared._broadcast', lambda *a, **k: None)
    calls = []
    monkeypatch.setattr("openprogram.runtime.conversation.turn_runtime.process_user_turn", lambda *a, **k: calls.append(a))
    updates = SelfUpdateStore()
    request = replace(_request(), session_id="p1", origin_assistant_id="a1")
    updates.create(request)
    updates.transition(request.update_id, UpdatePhase.ABORTED)
    original_head = store_fixture._open("p1")[1].head_id

    runner = JobRunner(max_workers=1)
    try:
        runner._reconcile_resources()
        runner._reconcile_resources()
        fresh = SessionStore(store_fixture.root_path)
        pair = fresh._open("p1")
        results = [n for n in pair[1].nodes_by_seq
                   if n.metadata.get("source") == "self_update_result"]
        assert len(results) == 1, "A terminal update must reach its session without a verifier or client"
        assert results[0].metadata["self_update"]["phase"] == "aborted"
        assert results[0].caller == "a1"
        assert pair[1].head_id == original_head
        assert runner.list_jobs("p1") == []
        assert calls == [], "Result notification must not start an LLM turn"
    finally:
        runner.shutdown()


@pytest.mark.parametrize("failure", ["history", "receipt"])
def test_runner_retries_interrupted_delivery_once(store_fixture, tmp_path, monkeypatch, failure):
    from openprogram.state import paths
    from openprogram.runtime.jobs.runner import JobRunner
    from openprogram.operations.self_update import SelfUpdateStore, UpdatePhase
    from openprogram.state.store import SessionStore
    from openprogram.state.store.session.conversation import Conversation

    monkeypatch.setattr(paths, "get_state_dir", lambda: tmp_path / "profile")
    monkeypatch.setattr('openprogram.runtime.jobs.runner.shared._broadcast', lambda *a, **k: None)
    updates = SelfUpdateStore()
    updates.create(replace(_request(), session_id="p1", origin_assistant_id="a1"))
    updates.transition("su_test", UpdatePhase.ABORTED)
    original_write = Conversation.add if failure == "history" else SelfUpdateStore._write_json
    failures = []

    def interrupted_write(self, *args, **kwargs):
        relevant = (args[0].metadata.get("source") == "self_update_result"
                    if failure == "history" else args[0].name == "delivery.json")
        if relevant and not failures:
            failures.append(failure)
            raise OSError("interrupted result persistence")
        return original_write(self, *args, **kwargs)

    monkeypatch.setattr(Conversation if failure == "history" else SelfUpdateStore,
                        "add" if failure == "history" else "_write_json", interrupted_write)
    runner = JobRunner(max_workers=1)
    try:
        assert failures == [failure]
        assert not (updates.root / "su_test" / "delivery.json").exists()
        runner._reconcile_resources()
        runner._reconcile_resources()
        fresh = SessionStore(store_fixture.root_path)
        index = fresh._open("p1")[1]
        results = [n for n in index.nodes_by_seq if n.metadata.get("source") == "self_update_result"]
        assert len(results) == 1
        assert index.head_id == "a1"
        receipt = updates._read_json(updates.root / "su_test" / "delivery.json", read_only=True)
        assert receipt["delivered"] == {"terminal": results[0].id}
    finally:
        runner.shutdown()


@pytest.mark.parametrize("missing", ["session", "origin"])
def test_missing_session_or_origin_remains_undelivered(store_fixture, tmp_path, monkeypatch, missing):
    from openprogram.state import paths
    from openprogram.runtime.jobs.runner import JobRunner
    from openprogram.operations.self_update import SelfUpdateStore, UpdatePhase

    monkeypatch.setattr(paths, "get_state_dir", lambda: tmp_path / "profile")
    updates = SelfUpdateStore()
    updates.create(replace(_request(), session_id="p1",
                           origin_assistant_id="missing" if missing == "origin" else "a1"))
    updates.transition("su_test", UpdatePhase.ABORTED)
    if missing == "session":
        store_fixture.delete_session("p1")
    runner = JobRunner(max_workers=1)
    try:
        runner._reconcile_resources()
        assert not (updates.root / "su_test" / "delivery.json").exists()
        if missing == "session":
            assert store_fixture._open("p1") is None
            assert not store_fixture._session_dir("p1").exists()
        else:
            assert not any(n.metadata.get("source") == "self_update_result"
                           for n in store_fixture._open("p1")[1].nodes_by_seq)
        assert updates.load("su_test").state.phase is UpdatePhase.ABORTED
        assert runner.list_jobs("p1") == []
    finally:
        runner.shutdown()


def test_one_unreadable_update_does_not_block_other_results(store_fixture, tmp_path, monkeypatch):
    from openprogram.state import paths
    from openprogram.operations.self_update import SelfUpdateStore, UpdatePhase
    from openprogram.operations.self_update.delivery.delivery import deliver_pending

    monkeypatch.setattr(paths, "get_state_dir", lambda: tmp_path / "profile")
    monkeypatch.setattr('openprogram.runtime.jobs.runner.shared._broadcast', lambda *a, **k: None)
    updates = SelfUpdateStore()
    for update_id in ("su_broken", "su_test"):
        updates.create(replace(_request(), update_id=update_id, session_id="p1", origin_assistant_id="a1"))
        updates.transition(update_id, UpdatePhase.ABORTED)
    (updates.root / "su_broken" / "delivery.json").write_text('{"schema": 1}')

    assert deliver_pending() == 1
    index = store_fixture._open("p1")[1]
    delivered = [n.metadata["self_update"]["update_id"] for n in index.nodes_by_seq
                 if n.metadata.get("source") == "self_update_result"]
    assert delivered == ["su_test"]


def test_a_delivered_update_is_read_again_only_when_its_files_change(store_fixture, tmp_path, monkeypatch):
    from openprogram.state import paths
    from openprogram.operations.self_update import SelfUpdateStore, UpdatePhase
    from openprogram.operations.self_update.delivery import delivery

    monkeypatch.setattr(paths, "get_state_dir", lambda: tmp_path / "profile")
    monkeypatch.setattr('openprogram.runtime.jobs.runner.shared._broadcast', lambda *a, **k: None)
    monkeypatch.setattr(delivery, "_settled", {})
    clock = [0.0]
    monkeypatch.setattr(delivery, "_clock", lambda: clock[0])
    updates = SelfUpdateStore()
    updates.create(replace(_request(), session_id="p1", origin_assistant_id="a1"))
    updates.transition("su_test", UpdatePhase.ABORTED)
    projected = []
    project = delivery._project
    monkeypatch.setattr(delivery, "_project",
                        lambda store, record: projected.append(record.request.update_id) or project(store, record))

    assert delivery.deliver_pending() == 1
    assert delivery.deliver_pending() == 0, "the pass after a delivery finds nothing left"
    read = len(projected)
    for _ in range(3):
        assert delivery.deliver_pending() == 0
    assert len(projected) == read, "an update with every result delivered is not projected on each pass"

    receipt = updates.root / "su_test" / "delivery.json"
    receipt.write_text(receipt.read_text().replace('"terminal"', '"earlier"'))
    assert delivery.deliver_pending() == 1, "a changed file is looked at on the next pass"
    read = len(projected)
    assert delivery.deliver_pending() == 0
    assert delivery.deliver_pending() == 0
    clock[0] += delivery.RECHECK_SECONDS
    assert delivery.deliver_pending() == 0
    assert len(projected) > read + 1, "and every update is checked in full again after five minutes"


def test_persist_opens_session_once_outside_session_lock_and_skips_lock_for_noops(store_fixture, tmp_path, monkeypatch):
    from contextlib import contextmanager

    from openprogram.operations.self_update import SelfUpdateStore, UpdatePhase
    from openprogram.operations.self_update.delivery import delivery
    from openprogram.state import paths

    monkeypatch.setattr(paths, "get_state_dir", lambda: tmp_path / "profile")
    monkeypatch.setattr("openprogram.runtime.jobs.runner.shared._broadcast", lambda *a, **k: None)

    updates = SelfUpdateStore()
    updates.create(replace(_request(), session_id="p1", origin_assistant_id="a1"))
    updates.transition("su_test", UpdatePhase.ABORTED)
    record = updates.load("su_test")
    snapshot = delivery._project(updates, record)
    node_id = "su_result_lock_test"

    orig_open = store_fixture._open
    orig_lock = store_fixture._session_lock
    orig_head_lock = store_fixture._head_file_lock
    open_events: list[bool] = []
    lock_acquisitions = 0

    def tracked_open(session_id, *args, **kwargs):
        held = orig_lock(session_id).held_by_current_thread()
        open_events.append(held)
        return orig_open(session_id, *args, **kwargs)

    @contextmanager
    def tracked_head_lock(session_log, *args, **kwargs):
        nonlocal lock_acquisitions
        lock_acquisitions += 1
        with orig_head_lock(session_log, *args, **kwargs):
            yield

    monkeypatch.setattr(store_fixture, "_open", tracked_open)
    monkeypatch.setattr(store_fixture, "_head_file_lock", tracked_head_lock)

    # 1. Fresh delivery: exactly one db._open(), performed outside _session_lock.
    assert delivery._persist(store_fixture, snapshot, "terminal", node_id) is True
    assert open_events == [False], f"expected 1 unlocked _open, saw {open_events}"
    # Outer _head_file_lock + inner re-entrant _append_batch _head_file_lock, zero extra _open calls.
    assert lock_acquisitions == 2

    # 2. Already-delivered node: read-only check returns True with 0 lock acquisitions and 1 unlocked _open.
    open_events.clear()
    lock_acquisitions = 0
    assert delivery._persist(store_fixture, snapshot, "terminal", node_id) is True
    assert open_events == [False]
    assert lock_acquisitions == 0

    # 3. Identity conflict on existing node still fails closed with ValueError without acquiring write lock.
    open_events.clear()
    lock_acquisitions = 0
    with pytest.raises(ValueError, match="identity conflicts"):
        delivery._persist(store_fixture, snapshot, "diagnosis:done", node_id)
    assert open_events == [False]
    assert lock_acquisitions == 0

    # 4. Missing origin or missing session returns False without acquiring write lock.
    open_events.clear()
    lock_acquisitions = 0
    assert delivery._persist(store_fixture, {**snapshot, "origin_assistant_id": "missing"}, "terminal", "n2") is False
    assert delivery._persist(store_fixture, {**snapshot, "session_id": "no-such-session"}, "terminal", "n3") is False
    assert open_events == [False, False]
    assert lock_acquisitions == 0
