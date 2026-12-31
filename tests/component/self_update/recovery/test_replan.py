"""Real Agent update pause and fresh planning after a tool contract change."""

import time

from tests.component.agent.execution.test_agent_continuation_real import _chat, _wait
from tests.component.agent.execution import test_agent_continuation_real as _test_agent_continuation_real


import pytest

# Shared pytest fixtures, bound at module level so pytest collects them here.
real_agent_chat = _test_agent_continuation_real.real_agent_chat


@pytest.mark.parametrize("elapsed,enabled", [(60, True), (7201, True), (60, False)])
def test_exact_update_replans(real_agent_chat, tmp_path, monkeypatch, elapsed, enabled):
    from tests.component.providers.scripted_provider import ScriptedText
    from openprogram.operations.self_update import SelfUpdateStore
    from openprogram.operations.self_update import UpdatePhase
    from openprogram.operations.self_update.delivery import restart
    from openprogram.operations.self_update.control.maintenance import enter_maintenance
    from openprogram.operations.self_update.control.maintenance import leave_maintenance
    from openprogram.runtime.jobs.runner import JobRunner
    from tests.component.self_update.control.test_restart import _ask_for_a_checkpoint
    from tests.unit.self_update.test_store import _request

    monkeypatch.setattr("openprogram.host.worker.lock.is_held_by", lambda _pid: True)
    h = real_agent_chat
    # This scripted provider has deterministic usage and no external billing.
    # Job dispatch requires an audited identity even in an in-process test.
    from openprogram.models.providers.catalog import api_registry
    from openprogram.models.providers.streaming import budget

    monkeypatch.setitem(api_registry._audited_accounting, id(h.provider), {h.model.api})
    monkeypatch.setattr(
        budget, "_BYTE_BOUNDED_APIS", budget._BYTE_BOUNDED_APIS | {h.model.api}
    )
    monkeypatch.setattr("openprogram.state.paths.get_state_dir", lambda: tmp_path / "state")
    monkeypatch.setattr("openprogram.runtime.execution.store.default_store", lambda: h.store)
    monkeypatch.setattr(
        "openprogram.runtime.execution.control.default_control_service", lambda: h.control
    )
    monkeypatch.setattr("openprogram.state.store.default_store", lambda: h.sessions)
    h.provider.add_response(ScriptedText("old answer"))
    h.provider.add_response(ScriptedText("replanned answer"))
    h.provider.block_calls.add(0)
    ex = _chat(h)
    _wait(h.provider.entered.is_set)
    updates = SelfUpdateStore()
    updates.create(_request())
    updates.transition("su_test", UpdatePhase.BUILDING)
    updates.transition("su_test", UpdatePhase.READY)
    updates.transition("su_test", UpdatePhase.ACTIVATING)
    _ask_for_a_checkpoint(updates)
    runner = JobRunner(max_workers=1)
    monkeypatch.setattr('openprogram.runtime.jobs.runner.shared._runner', runner)
    try:
        assert runner._execution_store is h.store
        enter_maintenance("su_test", deadline=time.time() + 60)
        restart.reconcile(runner)
        h.provider.release.set()
        _wait(lambda: h.store.get_execution(ex.execution_id).status.value == "paused")
        h.tools.implementation_variant = "changed"
        updates.transition("su_test", UpdatePhase.ABORTED)
        from openprogram.runtime.execution.recovery import restart as policy
        monkeypatch.setattr(policy, "window_seconds", lambda: 7200)
        stopped = updates.load("su_test").state.updated_at
        monkeypatch.setattr(policy, "time", lambda: stopped + elapsed)
        if not enabled:
            monkeypatch.setattr(policy, "window_seconds", lambda: 0)
        leave_maintenance("su_test")
        restart.reconcile(runner)
        restart.reconcile(runner)
        jid = restart._command_id("su_test", ex.execution_id, "replan")
        if elapsed > 7200 or not enabled:
            assert runner.get_job(jid) is None
            assert h.store.get_execution(ex.execution_id).status.value == "paused"
            assert h.provider.call_count == 1
            return
        assert runner.get_job(jid) is not None
        _wait(
            lambda: h.store.get_execution(jid).status.value in {"completed", "failed"},
            detail=lambda: {
                "execution": h.store.get_execution(jid).status.value,
                "job_error": runner.get_job(jid).error,
                "calls": h.provider.call_count,
                "outcomes": h.outcomes,
                "activation_errors": h.activation_errors,
            },
        )
        assert h.store.get_execution(jid).status.value == "completed"
        assert h.provider.call_count == 2
        restart.reconcile(runner)
        assert h.provider.call_count == 2
        # A later update in the same conversation must still wake its origin.
        from dataclasses import replace
        from openprogram.operations.self_update.control.continuation import config_evidence
        from openprogram.operations.self_update.control.continuation import reconcile as followup
        from openprogram.runtime.permissions.authority import owner_authority, owner_principal_id

        authority = owner_authority(owner_principal_id())
        authority.update(speaker_kind="agent", interaction="background")
        config = dict(
            schema=1,
            agent_id=ex.agent_id if hasattr(ex, "agent_id") else "main",
            authority=authority,
            profile_snapshot={},
            model_override=None,
            tools_override=[],
            permission=dict(mode="ask", rules=None),
        )
        source = h.store.get_execution_input(ex.execution_id)
        req = replace(
            _request(),
            update_id="su_second",
            session_id=ex.session_id,
            origin_assistant_id=source.assistant_message_id,
            agent_id=config["agent_id"],
            pre_update_evidence=(config_evidence(config),),
        )
        monkeypatch.setattr(policy, "time", time.time)
        updates.create(req, continuation_config=config)
        updates.transition("su_second", UpdatePhase.ABORTED)
        followup(runner)
        assert runner.get_job("self-update:su_second:continue:1") is not None
    finally:
        runner.shutdown()
