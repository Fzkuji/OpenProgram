"""Approve or deny one waiting approval: ``openprogram approvals decide`` and ``/api/approvals/{id}/decide``."""
from __future__ import annotations

import logging
import secrets
from typing import Any, Mapping

from openprogram.host._platform.language import Both

_log = logging.getLogger(__name__)


def resolve_durable_wait(
    wait_id: str,
    *,
    decision: str,
    scope: str = "once",
    reason: str = "",
    actor: Mapping[str, Any] | None = None,
    store: Any = None,
) -> dict[str, Any]:
    """Answer a wait of the execution store. One that has ended already is reported as it ended."""
    from openprogram.runtime.execution import default_store
    from openprogram.runtime.execution.model import CommandKind
    from openprogram.runtime.execution.waits import DurableWaitStore, WaitStatus

    decision = str(decision or "").strip().lower()
    if decision not in {"approve", "deny"}:
        raise ValueError("decision must be 'approve' or 'deny'")
    scope = str(scope or "once").strip().lower()
    if scope not in {"once", "session", "always"}:
        raise ValueError("invalid approval scope")

    store = store if store is not None else default_store()
    waits = DurableWaitStore(store)
    wait = waits.get_wait(wait_id)
    if wait is None:
        raise LookupError(Both(f"wait not found: {wait_id}", f"找不到这个等待：{wait_id}"))
    if wait.status not in {WaitStatus.OPEN, WaitStatus.CLAIMED}:
        return {
            "wait_id": wait_id,
            "execution_id": wait.execution_id,
            "status": wait.status.value,
            "outcome": wait.outcome,
            "already_resolved": True,
        }
    execution = store.get_execution(wait.execution_id)
    if execution is None:
        raise LookupError(Both(f"execution not found: {wait.execution_id}", f"找不到这次执行：{wait.execution_id}"))

    if decision == "deny":
        kind, answer = CommandKind.WAIT_DECLINE, str(reason or "denied")
    else:
        kind = CommandKind.WAIT_ANSWER
        answer = True if wait.kind == "confirm" else {"answer": "allow", "scope": scope}
    actor = dict(actor or {"kind": "owner", "id": "approvals", "principal_id": "owner"})
    command, ended, _duplicate = waits.resolve_with_command(
        command_id=f"cmd_{secrets.token_hex(12)}",
        execution_id=wait.execution_id,
        expected_version=execution.status_version,
        actor=actor,
        kind=kind,
        wait_id=wait_id,
        generation=wait.claim_generation,
        answer=answer,
    )
    try:
        from openprogram.state.audit_chain import get_audit_chain_store

        get_audit_chain_store().append(
            category="approval",
            action="approval.decided",
            outcome=decision,
            actor_principal=str(actor.get("principal_id") or actor.get("id") or "unknown"),
            resource=f"wait:{wait_id}",
            metadata={"execution_id": wait.execution_id, "scope": scope},
        )
    except Exception:
        _log.debug("Audit chain append skipped for approval %s", wait_id, exc_info=True)
    return {
        "wait_id": ended.wait_id,
        "execution_id": ended.execution_id,
        "command_id": command.command_id,
        "status": ended.status.value,
        "outcome": ended.outcome,
        "decision": decision,
        "scope": scope if decision == "approve" else None,
        "already_resolved": False,
    }


__all__ = ["resolve_durable_wait"]
