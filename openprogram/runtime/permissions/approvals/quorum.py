"""Four-Eyes M-of-N approval quorum evaluator with ABAC & DurableWaitStore integration."""
from __future__ import annotations

import asyncio
import concurrent.futures
import contextlib
import inspect
import logging
import secrets
import threading
import time
from typing import Any, Callable, Iterable

from openprogram.runtime.execution.model import CommandKind
from openprogram.runtime.execution.waits import (
    DurableWaitStore,
    resolve_wait_requester_actor,
    resolve_wait_workspace_id,
)
from openprogram.state.abac_policy import get_abac_policy_engine
from openprogram.state.audit_chain import get_audit_chain_store
from openprogram.state.session_collab import (
    SessionCollabStore,
    get_session_collab_store,
)

_log = logging.getLogger(__name__)
_LOCK = threading.Lock()
_DEFAULT_QUORUM_EVALUATOR: QuorumApprovalEvaluator | None = None
_QUORUM_WAIT_RESUME_HOOK: Callable[[Any, Any], Any] | None = None


def _run_hook_result(res: Any) -> None:
    if not inspect.isawaitable(res):
        return
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        asyncio.run(res)
        return
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        pool.submit(asyncio.run, res).result()


def register_quorum_wait_resume_hook(hook: Callable[[Any, Any], Any] | None) -> None:
    """Register or clear a host callback invoked when a quorum resolves a DurableWait."""
    global _QUORUM_WAIT_RESUME_HOOK
    with _LOCK:
        _QUORUM_WAIT_RESUME_HOOK = hook


def get_quorum_wait_resume_hook() -> Callable[[Any, Any], Any] | None:
    """Return the active quorum wait-resolution resume hook, if any."""
    with _LOCK:
        return _QUORUM_WAIT_RESUME_HOOK


def reset_quorum_wait_resume_hook() -> None:
    """Clear the quorum wait-resolution resume hook (primarily for tests)."""
    register_quorum_wait_resume_hook(None)


class QuorumApprovalEvaluator:
    """Coordinates M-of-N distinct-principal approval quorums, ABAC triggers & DurableWaitStore."""

    def __init__(
        self,
        *,
        store: SessionCollabStore | None = None,
        wait_store: DurableWaitStore | None = None,
        on_wait_resolved: Callable[[Any, Any], Any] | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._store = store
        self._wait_store = wait_store
        self._on_wait_resolved = on_wait_resolved
        self._clock = clock

    def _st(self) -> SessionCollabStore:
        if self._store is None:
            self._store = get_session_collab_store()
        return self._store

    def _resolve_wait_store(self, wait_store: DurableWaitStore | None = None) -> DurableWaitStore | None:
        if wait_store is not None:
            return wait_store
        if self._wait_store is not None:
            return self._wait_store
        try:
            from openprogram.runtime.execution.store import default_store

            return DurableWaitStore(default_store())
        except Exception:
            _log.debug("quorum wait_store lookup skipped", exc_info=True)
        return None

    def open_quorum(
        self,
        *,
        approval_id: str | None = None,
        workspace_id: str = "default",
        org_id: str | None = None,
        session_id: str | None = None,
        execution_id: str | None = None,
        action_summary: str = "",
        required_approvals: int = 2,
        distinct_principals_only: bool = True,
        eligible_roles: Iterable[str] = ("approver", "owner"),
        created_by: str = "system",
        ttl_s: float | None = None,
    ) -> dict[str, Any]:
        eff_req = int(required_approvals)
        eff_distinct = bool(distinct_principals_only)
        eff_ws = str(workspace_id or "default").strip() or "default"
        wstore = self._resolve_wait_store()
        if approval_id and wstore is not None:
            wrec = wstore.get_wait(approval_id)
            if wrec is not None and wrec.kind in {"approval", "confirm"}:
                exec_rec = wstore.executions.get_execution(wrec.execution_id)
                wait_ws = resolve_wait_workspace_id(wrec, exec_rec)
                if eff_ws != wait_ws:
                    raise PermissionError("cross_workspace_quorum_forbidden")
                req_doc = dict(wrec.request) if isinstance(wrec.request, dict) else {}
                policy_min = self.check_policy_quorum(
                    actor=resolve_wait_requester_actor(wrec, {"kind": "agent", "principal_id": created_by}),
                    action=str(req_doc.get("tool") or req_doc.get("action") or wrec.kind),
                    resource=req_doc,
                    workspace_id=wait_ws,
                    org_id=org_id,
                )
                if policy_min >= 2:
                    if eff_req < policy_min:
                        raise ValueError(f"quorum_below_policy_minimum: policy requires {policy_min} distinct approvals")
                    if not eff_distinct:
                        raise ValueError("quorum_distinct_principals_required: ABAC requires distinct principals")
        rec = self._st().create_quorum(
            approval_id=approval_id,
            workspace_id=eff_ws,
            org_id=org_id,
            session_id=session_id,
            execution_id=execution_id,
            action_summary=action_summary,
            required_approvals=eff_req,
            distinct_principals_only=eff_distinct,
            eligible_roles=eligible_roles,
            created_by=created_by,
            ttl_s=ttl_s,
            now=self._clock(),
        )
        with contextlib.suppress(Exception):
            get_audit_chain_store().append(
                category="approval_quorum",
                action="quorum.opened",
                outcome="pending",
                actor_principal=created_by,
                workspace_id=rec["workspace_id"],
                resource=rec["approval_id"],
                metadata={
                    "session_id": rec.get("session_id"),
                    "required_approvals": rec["required_approvals"],
                    "eligible_roles": rec["eligible_roles"],
                },
            )
        return rec

    def vote(
        self,
        approval_id: str,
        *,
        principal_id: str,
        decision: str,
        role: str | None = None,
        comment: str = "",
        scope: str = "once",
        workspace_id: str | None = None,
        wait_store: DurableWaitStore | None = None,
        on_wait_resolved: Callable[[Any, Any], Any] | None = None,
    ) -> dict[str, Any]:
        st = self._st()
        existing = st.get_quorum(approval_id, workspace_id=workspace_id)
        if existing is None:
            raise FileNotFoundError(f"approval quorum {approval_id!r} not found")

        eff_role = str(role or "").strip() or None
        if eff_role is None and existing.get("session_id"):
            collab = st.get_collaborator(str(existing["session_id"]), principal_id, now=self._clock())
            if collab is not None:
                eff_role = collab["role"]

        wstore = self._resolve_wait_store(wait_store)
        wrec_pre = wstore.get_wait(approval_id) if wstore is not None else None
        if wrec_pre is not None:
            exec_pre = wstore.executions.get_execution(wrec_pre.execution_id) if wstore is not None else None
            wait_ws = resolve_wait_workspace_id(wrec_pre, exec_pre)
            if wait_ws != existing["workspace_id"]:
                raise PermissionError("cross_workspace_wait_resolution_forbidden")

        updated = st.cast_vote(
            approval_id,
            principal_id=principal_id,
            decision=decision,
            role=eff_role,
            comment=comment,
            workspace_id=workspace_id,
            now=self._clock(),
        )

        norm_scope = str(scope or "once").strip().lower()
        if norm_scope not in {"once", "session", "always"}:
            norm_scope = "once"

        wait_resolved = False
        wait_resumed = False
        if updated["status"] in {"approved", "rejected"} and wstore is not None:
            wrec = wstore.get_wait(approval_id)
            if wrec is not None and wrec.status.value in {"open", "claimed"} and wrec.kind in {"approval", "confirm"}:
                exec_rec = wstore.executions.get_execution(wrec.execution_id)
                wait_ws = resolve_wait_workspace_id(wrec, exec_rec)
                if wait_ws != updated["workspace_id"]:
                    raise PermissionError("cross_workspace_wait_resolution_forbidden")
                expected_version = int(exec_rec.status_version) if exec_rec is not None else 0
                is_approve = updated["status"] == "approved"
                if is_approve:
                    allowed_scopes = (
                        wrec.policy_snapshot.get("allowed_scopes", ["once"])
                        if isinstance(wrec.policy_snapshot, dict)
                        else ["once"]
                    )
                    eff_scope = norm_scope if isinstance(allowed_scopes, (list, tuple, set)) and norm_scope in allowed_scopes else "once"
                    answer: Any = True if wrec.kind == "confirm" else {"answer": "approve", "scope": eff_scope}
                else:
                    answer = str(comment or f"Quorum rejected by {principal_id}")
                wstore.resolve_with_command(
                    command_id=f"cmd_qrm_{secrets.token_hex(8)}",
                    execution_id=wrec.execution_id,
                    expected_version=expected_version,
                    actor={"kind": "human", "principal_id": principal_id},
                    kind=CommandKind.WAIT_ANSWER if is_approve else CommandKind.WAIT_DECLINE,
                    wait_id=approval_id,
                    generation=wrec.claim_generation,
                    answer=answer,
                    bypass_quorum_check=True,
                )
                wait_resolved = True
                resume_hook = on_wait_resolved or self._on_wait_resolved or get_quorum_wait_resume_hook()
                if resume_hook is not None:
                    resolved_wait = wstore.get_wait(approval_id)
                    updated_exec = wstore.executions.get_execution(wrec.execution_id)
                    try:
                        _run_hook_result(resume_hook(resolved_wait, updated_exec))
                        wait_resumed = True
                    except Exception:
                        _log.debug("quorum wait resume hook failed for %s", approval_id, exc_info=True)

        with contextlib.suppress(Exception):
            get_audit_chain_store().append(
                category="approval_quorum",
                action=f"quorum.{updated['status']}" if updated["status"] in {"approved", "rejected"} else "quorum.vote",
                outcome=updated["status"],
                actor_principal=principal_id,
                workspace_id=updated["workspace_id"],
                resource=approval_id,
                metadata={
                    "decision": decision,
                    "votes_count": len(updated["votes"]),
                    "required_approvals": updated["required_approvals"],
                    "wait_resolved": wait_resolved,
                    "wait_resumed": wait_resumed,
                },
            )
        return {"quorum": updated, "wait_resolved": wait_resolved, "wait_resumed": wait_resumed}

    def check_policy_quorum(
        self,
        *,
        actor: dict[str, Any],
        action: str,
        resource: dict[str, Any],
        workspace_id: str = "default",
        org_id: str | None = None,
    ) -> int:
        from openprogram.state import abac_policy as _abac_mod
        from openprogram.state.paths import get_state_dir
        from openprogram.state.relational import configured_relational_dialect

        eng = _abac_mod._DEFAULT_ENGINE
        abac_present = (
            (eng is not None and eng._store is not None)
            or configured_relational_dialect() == "postgres"
            or (
                eng._default_db_path()
                if eng is not None
                else (get_state_dir() / "audit" / "abac_policies.sqlite")
            ).exists()
        )
        if not abac_present:
            return 1
        abac = get_abac_policy_engine()
        if not abac.has_active_policies():
            return 1
        try:
            dec = abac.evaluate(
                actor=actor,
                action=action,
                resource=resource,
                workspace_id=workspace_id,
                org_id=org_id,
            )
            if dec.effect == "require_approval":
                for matched in dec.matched_rules:
                    reason = str(matched.get("reason") or "")
                    if "quorum=" in reason:
                        tail = reason.split("quorum=", 1)[1].split()[0].strip(",;")
                        if tail.isdigit():
                            return max(2, min(int(tail), 10))
                return 2 if "four_eyes" in dec.reason.lower() or "quorum" in dec.reason.lower() else 1
        except Exception:
            _log.debug("quorum ABAC check fallback", exc_info=True)
        return 1


def get_quorum_approval_evaluator() -> QuorumApprovalEvaluator:
    global _DEFAULT_QUORUM_EVALUATOR
    with _LOCK:
        if _DEFAULT_QUORUM_EVALUATOR is None:
            _DEFAULT_QUORUM_EVALUATOR = QuorumApprovalEvaluator()
        return _DEFAULT_QUORUM_EVALUATOR


def reset_quorum_approval_evaluator() -> None:
    global _DEFAULT_QUORUM_EVALUATOR
    with _LOCK:
        _DEFAULT_QUORUM_EVALUATOR = None


__all__ = [
    "QuorumApprovalEvaluator",
    "get_quorum_approval_evaluator",
    "get_quorum_wait_resume_hook",
    "register_quorum_wait_resume_hook",
    "reset_quorum_approval_evaluator",
    "reset_quorum_wait_resume_hook",
]
