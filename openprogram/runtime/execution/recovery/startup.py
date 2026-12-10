"""The single startup recovery entry point for executions."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass



_log = logging.getLogger(__name__)
_PENDING_WAIT_RECOVERY_TASKS: set[asyncio.Task] = set()


def _recover_wait_outcomes(control_service) -> tuple[object, ...] | None:
    """Recover waits without nesting ``asyncio.run`` in an active loop."""
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(control_service.recover_wait_outcomes())

    task = loop.create_task(control_service.recover_wait_outcomes())
    _PENDING_WAIT_RECOVERY_TASKS.add(task)

    def _completed(done: asyncio.Task) -> None:
        _PENDING_WAIT_RECOVERY_TASKS.discard(done)
        try:
            done.result()
        except asyncio.CancelledError:
            return
        except Exception:
            _log.exception("failed to recover durable execution waits")

    task.add_done_callback(_completed)
    return None


@dataclass(frozen=True)
class StartupRecoveryResult:
    canonical: tuple[object, ...]
    effects_applied: int = 0
    waits_reclaimed: int = 0
    waits_expired: int = 0
    workflows_reconciled: int = 0


def recover_execution_startup(*, control_service=None) -> StartupRecoveryResult:
    """Recover executions, then finish the effects a previous worker left."""
    if control_service is None:
        # Resolve through the package export so application startup can
        # replace the single canonical service in tests and deployments.
        from openprogram.runtime.execution import default_control_service

        control_service = default_control_service()
    from ..store.ownership import owns_store_schema

    if not owns_store_schema(control_service.executions.path):
        # Another process holds worker.lock and owns every execution here.
        return StartupRecoveryResult(canonical=())
    # Recovery first fences or closes stale execution owners.  Only then can
    # a claimed wait be judged orphaned and returned to an authorized client.
    from ..waits import DurableWaitStore

    waits = DurableWaitStore(control_service.executions)
    canonical = tuple(control_service.recover_startup())
    waits.cancel_live_waits()
    waits_reclaimed = (
        waits.reclaim_expired_claims()
        + waits.reclaim_orphaned_claims()
    )
    waits_expired = waits.expire_due()
    # A committed answer/decline/timeout can survive a process stop between
    # recording its outcome and leasing the continuation attempt.  Recovery
    # consumes that durable saga after expiry processing; it never reads a
    # process-local question callback.
    _recover_wait_outcomes(control_service)
    from ..event_effects import ExecutionEventEffects
    from ..workflow_engine import WorkflowEngine, WorkflowRegistry, WorkflowStateStore
    from openprogram.state.backend_adapter import (
        distributed_coordination_enabled,
        get_state_backend_adapter,
    )
    from openprogram.state.relational import configured_relational_dialect, open_relational_store

    effects_applied = ExecutionEventEffects(control_service.executions).catch_up()
    wf_state_path = control_service.executions.path.parent / "workflows.sqlite"
    workflows_reconciled = 0
    is_pg = configured_relational_dialect() == "postgres"
    if is_pg or wf_state_path.exists():
        rel_store = open_relational_store("workflow_state", wf_state_path) if is_pg else None
        wf_store = WorkflowStateStore(wf_state_path, relational=rel_store)
        lock_adapter = get_state_backend_adapter() if distributed_coordination_enabled() else None
        try:
            workflows_reconciled = WorkflowEngine(
                registry=WorkflowRegistry(),
                state_store=wf_store,
                execution_store=control_service.executions,
                lock_adapter=lock_adapter,
            ).reconcile_startup()
        finally:
            wf_store.close()
    return StartupRecoveryResult(
        canonical=canonical, effects_applied=effects_applied,
        waits_reclaimed=waits_reclaimed, waits_expired=waits_expired,
        workflows_reconciled=workflows_reconciled,
    )
