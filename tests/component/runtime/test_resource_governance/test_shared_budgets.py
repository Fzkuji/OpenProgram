"""The budget belongs to the admitted work, including cross-session children."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from types import SimpleNamespace

from openprogram.models.usage.event import UsageEvent
from openprogram.runtime.execution.store import run_tables
from openprogram.runtime.execution.store.run_tables import RunTables
from openprogram.runtime.jobs.resource_governance import build_job_resource_view
from openprogram.state.subagent_envelope import (
    SubagentBudgetEnvelope,
    SubagentEnvelopeTracker,
    bind_subagent_envelope,
)

from tests.support.run_rows import write_run_rows

from ._support import Job, ResourceGovernor, ResourceLimits, UsageLedger, pytest, resolve_resource_limits


def _governor(tmp_path, settings):
    return ResourceGovernor(
        UsageLedger(tmp_path / "usage.db"),
        limit_resolver=lambda sid, _job: resolve_resource_limits(
            settings.get(sid, ResourceLimits()), scheduler_capacity=4,
        ),
    )


def _admit(governor, name, session, *, parent=None):
    job = Job(id=name, parent_session_id=session, parent_job_id=parent, prompt="hello", agent_id="local")
    result = governor.admit_job(job, persist=lambda _job: None)
    assert result.accepted, result.reason_code
    return job


def _reserve(governor, job, *, inputs=5, outputs=5, priced=True):
    price = SimpleNamespace(input=1, output=1, cache_read=0, cache_write=0, is_known=lambda: True)
    return governor.reserve_provider_request(
        job.id, input_token_upper_bound=inputs, requested_max_output_tokens=outputs,
        model=SimpleNamespace(max_tokens=1000, cost=price if priced else None),
    )


def _actual(event_id, session, *, tokens=6, cost=0.000006):
    return UsageEvent(
        event_id=event_id, session_id=session, provider="fake", model_id="test",
        input_tokens=tokens - 1, output_tokens=1, total_tokens=tokens,
        cost_source="model_catalog" if cost is not None else "unknown", cost_total=cost or 0.0,
    )


def _reload(governor):
    # The same records read into another process's empty tables.
    ledger = governor.ledger
    records = ledger.run_tables().records
    ledger._run_tables = RunTables(records)  # noqa: SLF001
    # A process has one set of tables for a folder of records.
    run_tables._tables_by_root[str(records.root.resolve())] = ledger._run_tables  # noqa: SLF001


def test_destination_usage_includes_all_incoming_work_and_survives_recovery(tmp_path):
    limits = {"A": ResourceLimits(max_total_tokens=40), "B": ResourceLimits(max_total_tokens=16)}
    governor = _governor(tmp_path, limits)
    parent = _admit(governor, "parent", "A")
    child = _admit(governor, "child", "B", parent=parent.id)
    sibling = _admit(governor, "peer", "B")
    request = _reserve(governor, child)
    governor.start_provider_request(request.reservation_id)
    _reload(governor)
    assert governor.recover_provider_reservations(now=10**12) == 0
    shared = build_job_resource_view(
        sibling, ledger=governor.ledger, resolved=resolve_resource_limits(limits["B"]),
    ).budget["shared_remaining"]
    assert shared["tokens"] == 6
    assert _reserve(governor, sibling, inputs=6).reason_code == "quota.token_exhausted"
    governor.settle_provider_request(request.reservation_id, _actual("actual", "B"))
    assert _reserve(governor, sibling).allowed
    assert not _reserve(governor, child, inputs=0, outputs=1).allowed
    assert _reserve(governor, parent, inputs=33, outputs=2).output_token_cap == 1


def test_owner_limit_change_is_read_at_each_reservation_in_every_ancestor_session(tmp_path):
    limits = {}
    governor = _governor(tmp_path, limits)
    parent = _admit(governor, "parent", "A")
    child = _admit(governor, "child", "B", parent=parent.id)
    grandchild = _admit(governor, "grandchild", "C", parent=child.id)
    limits["A"] = ResourceLimits(max_total_tokens=6)
    assert _reserve(governor, grandchild).output_token_cap == 1
    limits["B"] = ResourceLimits(max_total_tokens=6)
    limits["A"] = ResourceLimits(max_total_tokens=40)
    assert _reserve(governor, grandchild).reason_code == "quota.token_exhausted"
    limits["B"] = ResourceLimits(max_total_tokens=40)
    assert _reserve(governor, grandchild).allowed


def test_chain_returning_to_a_session_deducts_once_and_checks_every_shared_cost(tmp_path):
    limits = {"A": ResourceLimits(max_cost_usd="0.000020"), "B": ResourceLimits(max_cost_usd="0.000010")}
    governor = _governor(tmp_path, limits)
    parent = _admit(governor, "parent", "A")
    child = _admit(governor, "child", "B", parent=parent.id)
    grandchild = _admit(governor, "grandchild", "A", parent=child.id)
    assert _reserve(governor, grandchild).allowed
    assert _reserve(governor, child).reason_code == "quota.cost_exhausted"
    assert _reserve(governor, parent).allowed
    assert not _reserve(governor, parent).allowed


@pytest.mark.parametrize("limit,reason", [
    (ResourceLimits(max_total_tokens=10), "quota.token_exhausted"),
    (ResourceLimits(max_cost_usd="0.000010"), "quota.cost_exhausted"),
])
def test_competing_children_of_independent_roots_share_target_quota(tmp_path, limit, reason):
    governor = _governor(tmp_path, {"target": limit})
    jobs = []
    for name in ("A", "B"):
        root = _admit(governor, name, name)
        jobs.append(_admit(governor, "child-" + name, "target", parent=root.id))
    ready = Barrier(2, timeout=10)

    def run(job):
        ready.wait()
        return _reserve(governor, job)

    with ThreadPoolExecutor(max_workers=2) as pool:
        for _ in range(100):
            decisions = list(pool.map(run, jobs))
            assert sum(decision.allowed for decision in decisions) == 1
            assert [item.reason_code for item in decisions if not item.allowed] == [reason]
            winner = next(item for item in decisions if item.allowed)
            assert governor.release_provider_request(winner.reservation_id)


def test_unavailable_child_cost_is_not_free_to_another_job_in_that_session(tmp_path):
    governor = _governor(tmp_path, {"B": ResourceLimits(max_cost_usd="1")})
    root = _admit(governor, "root", "A")
    child = _admit(governor, "child", "B", parent=root.id)
    peer = _admit(governor, "peer", "B")
    assert _reserve(governor, child, priced=False).reason_code == "quota.cost_unavailable"
    plan = _reserve(governor, child)
    governor.start_provider_request(plan.reservation_id)
    governor.settle_provider_request(plan.reservation_id, _actual("unknown", "B", cost=None))
    assert _reserve(governor, peer).reason_code == "quota.cost_unavailable"


def test_prepared_operation_cannot_start_after_stop_or_release(tmp_path):
    governor = _governor(tmp_path, {})
    job = _admit(governor, "root", "A")
    claim = governor.claim_next(owner_instance_id="worker")
    plan = _reserve(governor, job)
    governor.request_stop(job.id, "cancel.user")
    assert not _reserve(governor, job).allowed
    with pytest.raises(RuntimeError):
        governor.start_provider_request(plan.reservation_id)
    assert governor.release_provider_request(plan.reservation_id)
    assert governor.release_job(
        job.id, "cancel.user", owner_instance_id="worker", lease_generation=claim.lease_generation,
    )
    assert not _reserve(governor, job).allowed


def test_one_request_identity_only_authorizes_one_start(tmp_path):
    governor = _governor(tmp_path, {})
    plan = _reserve(governor, _admit(governor, "root", "A"))
    governor.start_provider_request(plan.reservation_id)
    with pytest.raises(RuntimeError):
        governor.start_provider_request(plan.reservation_id)
    governor.settle_provider_request(plan.reservation_id, _actual("bill", "A"))
    with pytest.raises(RuntimeError):
        governor.start_provider_request(plan.reservation_id)


def test_an_event_from_another_request_cannot_free_the_next_allocation(tmp_path):
    governor = _governor(tmp_path, {"A": ResourceLimits(max_total_tokens=20)})
    root = _admit(governor, "root", "A")
    requests = [_reserve(governor, root) for _ in range(2)]
    for plan in requests:
        governor.start_provider_request(plan.reservation_id)
    governor.settle_provider_request(requests[0].reservation_id, _actual("bill", "A"))
    with pytest.raises(RuntimeError):
        governor.settle_provider_request(requests[1].reservation_id, _actual("bill", "A"))
    _reload(governor)
    governor.recover_provider_reservations(now=10**12)
    assert not _reserve(governor, root).allowed
    governor.settle_provider_request(requests[1].reservation_id, _actual("second", "A"))
    assert _reserve(governor, root).token_reservation == 8


def test_turn_and_tool_capacity_are_independent_and_charged_up_to_root():
    parent = SubagentEnvelopeTracker(SubagentBudgetEnvelope(max_turns=2, max_tool_calls=1))
    first, second = [SubagentEnvelopeTracker(SubagentBudgetEnvelope(), parent=parent) for _ in range(2)]
    assert first.try_consume_turn() is None
    assert first.try_consume_tool_call("read") is None
    assert second.try_consume_turn() is None
    assert "max_tool_calls" in second.try_consume_tool_call("write")
    assert "max_turns" in first.try_consume_turn()
    assert (parent.turns_used, parent.tool_calls_used) == (2, 1)
    assert (first.turns_used, second.tool_calls_used) == (1, 0)


def test_two_siblings_cannot_each_use_the_same_remaining_turn():
    root = SubagentEnvelopeTracker(SubagentBudgetEnvelope(max_turns=100))
    children = [SubagentEnvelopeTracker(SubagentBudgetEnvelope(), parent=root) for _ in range(2)]
    ready = Barrier(2, timeout=10)

    def run(child):
        ready.wait()
        return sum(child.try_consume_turn() is None for _ in range(100))

    with ThreadPoolExecutor(max_workers=2) as pool:
        counts = list(pool.map(run, children))
    assert sum(counts) == root.turns_used == 100
    assert [item.turns_used for item in children] == counts
    assert root.try_consume_tool_call("final-permitted-read") is None


def test_explicit_subagent_envelope_caps_real_provider_reservations_after_restart(tmp_path):
    governor = _governor(tmp_path, {})
    tracker = SubagentEnvelopeTracker(SubagentBudgetEnvelope(max_tokens=7, max_cost_usd=0.000010))
    with bind_subagent_envelope(tracker):
        child = _admit(governor, "child", "A")
    _reload(governor)
    denied = _reserve(governor, child, priced=False)
    assert denied.reason_code == "quota.cost_unavailable"
    assert _reserve(governor, child).output_token_cap == 2


def test_resume_cannot_dispatch_an_old_claims_reservation(tmp_path):
    governor = _governor(tmp_path, {})
    job = _admit(governor, "root", "A")
    claim = governor.claim_next(owner_instance_id="worker")
    old = _reserve(governor, job)
    assert governor.release_job(
        job.id, "paused", owner_instance_id="worker", lease_generation=claim.lease_generation,
    )
    assert governor.queue_resume(job.id, admission_id=job.admission_id, command_id="resume")
    claim2 = governor.claim_next(owner_instance_id="worker")
    assert claim2.lease_generation != claim.lease_generation
    with pytest.raises(RuntimeError):
        governor.start_provider_request(old.reservation_id)
    assert governor.release_provider_request(old.reservation_id)
    governor.start_provider_request(_reserve(governor, job).reservation_id)


def test_reservations_restored_from_older_usage_file_keep_exposure_but_cannot_start(tmp_path):
    import sqlite3

    from .test_run_table_storage import _older_usage_file

    path = tmp_path / "usage.db"
    _older_usage_file(path)
    with sqlite3.connect(path) as conn:
        conn.execute("""INSERT INTO usage_reservations VALUES
                       ('pending:token', 'old', 'under', 'token', 'reserved', 10, NULL, NULL, NULL, 4000000000)""")
        conn.execute("""INSERT INTO usage_reservations VALUES
                       ('sent:token', 'old', 'under', 'token', 'started', 20, NULL, 1, NULL, 10)""")
    governor = _governor(tmp_path, {"s1": ResourceLimits(max_total_tokens=100)})
    assert governor.try_start("old", owner_instance_id="worker")
    _reload(governor)
    assert governor.recover_provider_reservations(now=3000) == 0
    with pytest.raises(RuntimeError):
        governor.start_provider_request("pending")
    assert governor.ledger.resource_counts("s1", "old")["reserved_tokens"] == 70
    assert governor.recover_provider_reservations(now=5000000000) == 1
    assert governor.ledger.resource_counts("s1", "old")["reserved_tokens"] == 60
    assert governor.settle_provider_request("sent", _actual("old-bill", "s1")).job_id == "old"
    assert governor.ledger.resource_counts("s1", "old")["reserved_tokens"] == 40


def test_canonical_limit_matches_the_tightest_charged_ceiling(tmp_path):
    limits = {"A": ResourceLimits(max_total_tokens=90), "B": ResourceLimits(max_total_tokens=20)}
    governor = _governor(tmp_path, limits)
    parent = _admit(governor, "parent", "A")
    child = _admit(governor, "child", "B", parent=parent.id)
    assert governor.canonical_limits(child.id)["max_total_tokens"] == 20


def test_active_budget_is_not_evicted_by_other_subagents(monkeypatch):
    from openprogram.state import subagent_envelope as tracking

    monkeypatch.setattr(tracking, "_MAX_TRACKERS", 2)
    tracking.clear_envelope_trackers()
    try:
        trackers = [SubagentEnvelopeTracker(SubagentBudgetEnvelope(max_turns=1)) for _ in range(3)]
        for i, tracker in enumerate(trackers):
            tracking.register_envelope_tracker(str(i), tracker)
        assert tracking.get_envelope_tracker("0") is trackers[0]
        trackers[1].mark_finished()
        tracking.register_envelope_tracker("3", SubagentEnvelopeTracker(SubagentBudgetEnvelope()))
        assert tracking.get_envelope_tracker("1") is None
        assert tracking.get_envelope_tracker("0") is trackers[0]
    finally:
        tracking.clear_envelope_trackers()


def test_recovered_siblings_charge_each_durable_ancestor_once(tmp_path):
    from openprogram.state.subagent_envelope import clear_envelope_trackers

    governor = _governor(tmp_path, {})
    tracker = SubagentEnvelopeTracker(SubagentBudgetEnvelope(
        max_turns=10, max_tool_calls=2, read_only=True, allowed_tools=("read",),
    ))
    with bind_subagent_envelope(tracker):
        root = _admit(governor, "root", "A")
    children = [_admit(governor, name, name, parent=root.id) for name in ("first", "second")]
    claims = {
        job.id: governor.claim_next(only_job_id=job.id, owner_instance_id="worker")
        for job in (root, *children)
    }

    def recover(job):
        return governor.activate_job_budget(job.id, claims[job.id].lease_generation).tracker

    try:
        _reload(governor)
        active = list(map(recover, children))
        assert active[0].check_tool_allowed("write")
        assert active[0].check_tool_allowed("read") is None
        ready = Barrier(2, timeout=10)

        def run(child):
            ready.wait()
            return sum(child.try_consume_turn() is None for _ in range(10))

        with ThreadPoolExecutor(max_workers=2) as pool:
            assert sum(pool.map(run, active)) == 10
        assert active[0].try_consume_tool_call("read") is None
        clear_envelope_trackers()
        _reload(governor)
        root_tracker = recover(root)
        assert (root_tracker.turns_used, root_tracker.tool_calls_used) == (10, 1)
        assert "max_turns" in root_tracker.try_consume_turn()
        assert root_tracker.try_consume_tool_call("read") is None
        assert "max_tool_calls" in recover(children[1]).try_consume_tool_call("read")
    finally:
        clear_envelope_trackers()


def test_resumed_envelope_refuses_old_attempt_and_preserves_prior_charges(tmp_path):
    from openprogram.state.subagent_envelope import clear_envelope_trackers

    governor = _governor(tmp_path, {})
    with bind_subagent_envelope(SubagentEnvelopeTracker(SubagentBudgetEnvelope(max_turns=2))):
        job = _admit(governor, "root", "A")
    try:
        claim = governor.claim_next(owner_instance_id="worker")
        old = governor.activate_job_budget(job.id, claim.lease_generation).tracker
        assert old.try_consume_turn() is None
        assert governor.release_job(
            job.id, "paused", owner_instance_id="worker", lease_generation=claim.lease_generation,
        )
        assert governor.queue_resume(job.id, admission_id=job.admission_id, command_id="resume")
        claim2 = governor.claim_next(owner_instance_id="worker")
        new = governor.activate_job_budget(job.id, claim2.lease_generation).tracker
        assert old.try_consume_turn() is not None
        assert new.try_consume_turn() is None
        assert "max_turns" in new.try_consume_turn()
    finally:
        clear_envelope_trackers()


def test_fractional_charges_accumulate_before_rounding_and_constrain_next_request(tmp_path):
    limits = ResourceLimits(max_cost_usd="0.000011")
    governor = _governor(tmp_path, {"A": limits})
    job = _admit(governor, "root", "A")
    for n in range(3):
        request = _reserve(governor, job, inputs=0, outputs=1)
        governor.start_provider_request(request.reservation_id)
        governor.settle_provider_request(request.reservation_id, _actual(f"tiny-{n}", "A", tokens=1, cost=0.0000004))
    view = build_job_resource_view(job, ledger=governor.ledger, resolved=resolve_resource_limits(limits))
    assert view.budget["cost_usd"]["actual"] == "0.000002"
    assert view.budget["shared_remaining"]["cost_usd"] == "0.000009"
    assert _reserve(governor, job).reason_code == "quota.cost_exhausted"
    assert _reserve(governor, job, inputs=5, outputs=4).allowed


def test_new_cost_ceiling_cannot_ignore_unpriced_inflight_work(tmp_path):
    settings = {}
    governor = _governor(tmp_path, settings)
    root = _admit(governor, "root", "A")
    child = _admit(governor, "child", "B", parent=root.id)
    pending = _reserve(governor, child, priced=False)
    governor.start_provider_request(pending.reservation_id)
    settings["A"] = ResourceLimits(max_cost_usd="0.000020")
    assert _reserve(governor, root).reason_code == "quota.cost_unavailable"
    governor.settle_provider_request(pending.reservation_id, _actual("known", "B"))
    assert _reserve(governor, root).allowed


def test_rows_without_a_generation_keeps_started_exposure(tmp_path):
    governor = _governor(tmp_path, {"A": ResourceLimits(max_total_tokens=10)})
    job = _admit(governor, "root", "A")
    claim = governor.claim_next(owner_instance_id="worker")
    tables = governor.ledger.run_tables()
    # Rows written before these optional fields existed, without a schema rewrite.
    scope = tables.handle.get("budget_scopes", job.budget_scope_id)
    for field in ("subagent_envelope_json", "wall_deadline", "turns_used", "tool_calls_used"):
        scope.pop(field, None)
    tables.records.append_global([{"t": "budget_scopes", "r": scope}])
    write_run_rows(tables.records.sessions, "A", [
        ("usage_reservations", {
            "job_id": job.id, "budget_scope_id": job.budget_scope_id, "session_id": "A",
            "reservation_id": name + ":token", "kind": "token", "reserved_tokens": 5,
            "state": state, "expires_at": 4000000000,
        }) for name, state in (("old", "reserved"), ("started", "started"))
    ])
    _reload(governor)
    assert governor.activate_job_budget(job.id, claim.lease_generation).tracker is None
    with pytest.raises(RuntimeError, match="active Job claim"):
        governor.start_provider_request("old")
    assert not _reserve(governor, job).allowed
    assert governor.recover_provider_reservations(now=5000000000) == 1
    assert _reserve(governor, job, inputs=0).token_reservation == 5


def test_a_requeued_claim_cannot_start_work_while_waiting_for_an_owner(tmp_path):
    governor = _governor(tmp_path, {})
    job = _admit(governor, "root", "A")
    claim = governor.claim_next(owner_instance_id="worker")
    old = _reserve(governor, job)
    assert governor.requeue_job(job.id, owner_instance_id="worker", lease_generation=claim.lease_generation)
    with pytest.raises(RuntimeError):
        governor.start_provider_request(old.reservation_id)
    assert not _reserve(governor, job).allowed
    assert governor.release_provider_request(old.reservation_id)
    assert governor.claim_next(owner_instance_id="worker")
    assert _reserve(governor, job).allowed


def test_durable_step_write_failure_leaves_all_counters_unchanged(tmp_path, monkeypatch):
    from openprogram.state.subagent_envelope import clear_envelope_trackers

    governor = _governor(tmp_path, {})
    with bind_subagent_envelope(SubagentEnvelopeTracker(SubagentBudgetEnvelope(max_turns=1))):
        root = _admit(governor, "root", "A")
        child = _admit(governor, "child", "B", parent=root.id)
    root_claim = governor.claim_next(owner_instance_id="worker")
    child_claim = governor.claim_next(owner_instance_id="worker")
    try:
        tracker = governor.activate_job_budget(child.id, child_claim.lease_generation).tracker

        def fail(_changes):
            raise OSError("interrupted")

        with monkeypatch.context() as patch:
            patch.setattr(governor.ledger.run_tables().records, "append_global", fail)
            with pytest.raises(OSError, match="interrupted"):
                tracker.try_consume_turn()
        assert tracker.turns_used == 0
        clear_envelope_trackers()
        _reload(governor)
        tracker = governor.activate_job_budget(child.id, child_claim.lease_generation).tracker
        assert tracker.turns_used == 0
        assert tracker.try_consume_turn() is None
        root_tracker = governor.activate_job_budget(root.id, root_claim.lease_generation).tracker
        assert root_tracker.turns_used == 1
    finally:
        clear_envelope_trackers()


def test_new_jobs_do_not_inherit_the_sessions_first_runtime_snapshot(tmp_path):
    settings = {"A": ResourceLimits(max_runtime_seconds=2, idle_timeout_seconds=1)}
    governor = _governor(tmp_path, settings)
    old = _admit(governor, "old", "A")
    settings["A"] = ResourceLimits(max_runtime_seconds=30, idle_timeout_seconds=20)
    new = _admit(governor, "new", "A")
    child = _admit(governor, "child", "B", parent=new.id)
    assert governor.job_time_limits(old.id) == (2, 1)
    assert governor.canonical_limits(new.id)["max_runtime_seconds"] == 30
    assert governor.job_time_limits(child.id) == (30, 20)
    assert governor.canonical_limits(child.id)["idle_timeout_seconds"] == 20


def test_import_keeps_unsettled_work_after_its_admission_was_released(tmp_path):
    import sqlite3

    from .test_run_table_storage import _older_usage_file

    path = tmp_path / "usage.db"
    _older_usage_file(path)
    with sqlite3.connect(path) as conn:
        conn.execute("""INSERT INTO usage_reservations VALUES
                       ('pending:token', 'done', 'finished', 'token', 'started', 20, NULL, 1, NULL, 10)""")
    governor = _governor(tmp_path, {"s2": ResourceLimits(max_total_tokens=20)})
    peer = _admit(governor, "peer", "s2")
    _reload(governor)
    assert governor.recover_provider_reservations(now=10**12) == 0
    assert governor.ledger.resource_counts("s2", "done")["reserved_tokens"] == 20
    assert _reserve(governor, peer).reason_code == "quota.token_exhausted"
    governor.settle_provider_request("pending", _actual("late", "s2"))
    _reload(governor)
    assert _reserve(governor, peer, outputs=15).output_token_cap == 9


@pytest.mark.parametrize("parent_active", [True, False])
def test_import_preserves_each_job_owners_session_before_new_work(tmp_path, parent_active):
    import sqlite3

    from .test_run_table_storage import _older_usage_file

    path = tmp_path / "usage.db"
    _older_usage_file(path)
    with sqlite3.connect(path) as conn:
        conn.execute("UPDATE budget_scopes SET parent_scope_id='under' WHERE budget_scope_id='finished'")
        conn.execute("UPDATE job_admissions SET state='queued', parent_job_id='old' WHERE job_id='done'")
        if not parent_active:
            conn.execute("UPDATE job_admissions SET state='released' WHERE job_id='old'")
            conn.execute("UPDATE usage_reservations SET state='settled' WHERE job_id='old'")
    governor = _governor(tmp_path, {"s2": ResourceLimits(max_total_tokens=10)})
    if parent_active:
        assert governor.try_start("old", owner_instance_id="worker")
    assert governor.try_start("done", owner_instance_id="worker")
    _reload(governor)
    child = SimpleNamespace(id="done")
    budget = _reserve(governor, child)
    assert budget.allowed, budget.reason_code
    assert _reserve(governor, child).reason_code == "quota.token_exhausted"
    governor.start_provider_request(budget.reservation_id)
    assert governor.ledger.stored_run_table_rows() is None


def test_import_counts_one_unsettled_grandchild_in_all_three_sessions(tmp_path):
    import sqlite3

    from .test_run_table_storage import _older_usage_file

    path = tmp_path / "usage.db"
    _older_usage_file(path)
    with sqlite3.connect(path) as conn:
        conn.executescript("""
            UPDATE budget_scopes SET parent_scope_id='under' WHERE budget_scope_id='finished';
            UPDATE job_admissions SET state='released' WHERE job_id='old';
            UPDATE job_admissions SET parent_job_id='old' WHERE job_id='done';
            UPDATE usage_reservations SET state='settled';
            INSERT INTO budget_scopes VALUES ('third', 'session', 's3', NULL, NULL, NULL, NULL, NULL, NULL, 1);
            INSERT INTO budget_scopes VALUES ('leaf', 'job', 's3', 'last', 'finished', NULL, NULL, NULL, NULL, 1);
            INSERT INTO job_admissions VALUES
                ('a3', 'last', 's3', 'done', NULL, NULL, 0, 'f', 'leaf', 'released', 3, 1);
            INSERT INTO usage_reservations VALUES
                ('late:token', 'last', 'leaf', 'token', 'started', 20, NULL, 1, NULL, 10),
                ('late:cost', 'last', 'leaf', 'cost', 'started', NULL, 20, 1, NULL, 10);
        """)
    settings = {
        "s1": ResourceLimits(max_total_tokens=20),
        "s2": ResourceLimits(max_cost_usd="0.000020"),
        "s3": ResourceLimits(max_total_tokens=20),
    }
    governor = _governor(tmp_path, settings)
    assert governor.has_live_jobs() is False
    _reload(governor)
    peers = [_admit(governor, "peer-" + sid, sid) for sid in settings]
    assert [_reserve(governor, job).reason_code for job in peers] == [
        "quota.token_exhausted", "quota.cost_exhausted", "quota.token_exhausted",
    ]
    governor.settle_provider_request("late", _actual("receipt", "s3"))
    _reload(governor)
    for peer in peers:
        assert _reserve(governor, peer, inputs=5, outputs=9).allowed
