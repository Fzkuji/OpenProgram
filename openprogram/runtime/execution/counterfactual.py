"""Counterfactual replay and trajectory divergence diffing."""
from __future__ import annotations

import dataclasses
from dataclasses import dataclass, field
import inspect
import logging
import uuid
from typing import Any, Callable, Literal

from openprogram.runtime.execution.trajectory import TrajectoryBundle, TrajectoryStep

_log = logging.getLogger(__name__)


def _resolve_sandbox_snapshot_id(
    execution_id: str,
    checkpoint_id: str | None,
    explicit_snapshot_id: str | None,
) -> str | None:
    if explicit_snapshot_id:
        return str(explicit_snapshot_id).strip()
    try:
        from openprogram.host.backend.sandbox_snapshots import get_sandbox_snapshot_registry

        snap = get_sandbox_snapshot_registry().latest_for_execution(
            execution_id,
            checkpoint_id=checkpoint_id,
        )
        return snap.snapshot_id if snap is not None else None
    except Exception:
        _log.debug("sandbox snapshot lookup unavailable for %s", execution_id, exc_info=True)
        return None


def _sanitize_pty_spec(raw_spec: Any) -> dict[str, Any] | None:
    if not isinstance(raw_spec, dict):
        return None
    from openprogram.state.secrets.removal import remove_secrets

    cleaned: dict[str, Any] = {}
    for k, v in raw_spec.items():
        kl = str(k).strip().lower()
        if kl in {"headers", "env", "api_key", "secret_env", "authorization"}:
            continue
        if isinstance(v, str):
            cleaned[str(k)] = remove_secrets(v)
        else:
            cleaned[str(k)] = v
    return cleaned


def _fork_sandbox_sync(
    sandbox_backend: Any,
    resolved_snap_id: str | None,
    branch_execution_id: str,
    checkpoint_id: str | None,
) -> tuple[Any, dict[str, Any]]:
    forked_backend = sandbox_backend.fork(resolved_snap_id)
    forked_from = getattr(forked_backend, "forked_from_snapshot", None) or resolved_snap_id
    parent_ref = (
        getattr(sandbox_backend, "sandbox_id", None)
        or getattr(sandbox_backend, "container", None)
        or getattr(sandbox_backend, "backend_id", "parent")
    )
    child_ref = (
        getattr(forked_backend, "sandbox_id", None)
        or getattr(forked_backend, "container", None)
        or getattr(forked_backend, "backend_id", "fork")
    )
    backend_id = str(
        getattr(forked_backend, "backend_id", None)
        or getattr(sandbox_backend, "backend_id", "sandbox")
    )
    fork_snap_id = None
    try:
        from openprogram.host.backend.sandbox_snapshots import get_sandbox_snapshot_registry

        rec = get_sandbox_snapshot_registry().record(
            backend_id=backend_id,
            source_ref=str(parent_ref),
            artifact_ref=str(child_ref),
            parent_snapshot_id=str(forked_from) if forked_from else None,
            execution_id=branch_execution_id,
            checkpoint_id=checkpoint_id,
            metadata={"forked": True},
        )
        fork_snap_id = rec.snapshot_id
    except Exception:
        _log.debug("fork snapshot lineage record skipped for %s", branch_execution_id, exc_info=True)
    pty_spec = None
    if hasattr(forked_backend, "pty_stream_spec"):
        try:
            pty_spec = _sanitize_pty_spec(forked_backend.pty_stream_spec())
        except Exception:
            pty_spec = None
    summary: dict[str, Any] = {
        "forked": True,
        "backend_id": backend_id,
        "parent_snapshot_id": forked_from,
        "fork_snapshot_id": fork_snap_id,
        "sandbox_ref": str(child_ref),
    }
    if isinstance(pty_spec, dict):
        summary["pty_stream_spec"] = pty_spec
    return forked_backend, summary


@dataclass(frozen=True)
class CounterfactualOverride:
    fork_at_step: int = 0
    override_tool_results: dict[str | int, Any] = field(default_factory=dict)
    override_model: str | None = None
    override_prompt: str | None = None
    override_params: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class StepDiff:
    index: int
    name: str
    field: str
    baseline: Any
    counterfactual: Any


@dataclass(frozen=True)
class CounterfactualDiff:
    baseline_execution_id: str
    counterfactual_id: str
    fork_at_step: int
    diverged_at_step: int | None
    baseline_status: str
    counterfactual_status: str
    output_changed: bool
    tool_calls_delta: int
    token_delta: int
    cost_delta_usd: float
    step_diffs: tuple[StepDiff, ...]


class CounterfactualReplayEngine:
    """Replay trajectories from a fork point with overrides and compute exact diffs."""

    async def replay(
        self,
        baseline: TrajectoryBundle,
        override: CounterfactualOverride,
        *,
        step_executor: Callable[[TrajectoryStep, dict[str, Any]], Any] | None = None,
    ) -> tuple[TrajectoryBundle, CounterfactualDiff]:
        fork_idx = max(0, min(int(override.fork_at_step), len(baseline.steps)))
        replayed_steps: list[TrajectoryStep] = list(baseline.steps[:fork_idx])
        counterfactual_id = f"cf_{baseline.execution_id}_{uuid.uuid4().hex[:8]}"

        for step in baseline.steps[fork_idx:]:
            cur = step
            override_val = None
            has_tool_override = False
            if step.index in override.override_tool_results:
                override_val = override.override_tool_results[step.index]
                has_tool_override = True
            elif step.name in override.override_tool_results:
                override_val = override.override_tool_results[step.name]
                has_tool_override = True

            if has_tool_override:
                cur = dataclasses.replace(
                    cur,
                    output_data=override_val,
                    metadata={**cur.metadata, "counterfactual_override": "tool_result"},
                )

            if override.override_prompt is not None and step.kind in {"model", "turn", "event"} and step.index == fork_idx:
                cur = dataclasses.replace(
                    cur,
                    input_data=override.override_prompt,
                    metadata={**cur.metadata, "counterfactual_override": "prompt"},
                )

            if step_executor is not None:
                ctx = {
                    "override_model": override.override_model,
                    "override_prompt": override.override_prompt,
                    "override_params": dict(override.override_params),
                    "prior_steps": tuple(replayed_steps),
                    "fork_at_step": fork_idx,
                }
                res = step_executor(cur, ctx)
                if inspect.isawaitable(res):
                    res = await res
                if isinstance(res, TrajectoryStep):
                    cur = dataclasses.replace(res, index=step.index)

            replayed_steps.append(cur)

        if step_executor is None:
            # A simulated override spends nothing new. The original bill can
            # include usage not itemized on individual steps.
            tot_in = baseline.total_tokens_in
            tot_out = baseline.total_tokens_out
            tot_cost = baseline.total_cost_usd
        else:
            tot_in = sum(s.tokens_in for s in replayed_steps)
            tot_out = sum(s.tokens_out for s in replayed_steps)
            tot_cost = round(sum(s.cost_usd for s in replayed_steps), 8)
        if any(s.status in {"failed", "error"} for s in replayed_steps):
            cf_status = "failed"
        elif any(s.status == "cancelled" for s in replayed_steps):
            cf_status = "cancelled"
        elif step_executor is not None and baseline.status in {"failed", "error"}:
            cf_status = "completed"
        else:
            cf_status = baseline.status
        cf_bundle = TrajectoryBundle(
            execution_id=counterfactual_id,
            session_id=baseline.session_id,
            status=cf_status,
            created_at=baseline.created_at,
            steps=tuple(replayed_steps),
            total_tokens_in=tot_in,
            total_tokens_out=tot_out,
            total_cost_usd=tot_cost,
            checkpoints=baseline.checkpoints,
            metadata={
                **baseline.metadata,
                "baseline_execution_id": baseline.execution_id,
                "fork_at_step": fork_idx,
                "override_model": override.override_model,
            },
        )

        step_diffs: list[StepDiff] = []
        diverged_at: int | None = None
        for idx, (b_step, c_step) in enumerate(zip(baseline.steps, cf_bundle.steps)):
            for attr in ("name", "input_data", "output_data", "status", "tokens_in", "tokens_out"):
                bv = getattr(b_step, attr)
                cv = getattr(c_step, attr)
                if bv != cv:
                    if diverged_at is None:
                        diverged_at = idx
                    step_diffs.append(StepDiff(index=idx, name=c_step.name, field=attr, baseline=bv, counterfactual=cv))

        b_last = baseline.steps[-1].output_data if baseline.steps else None
        c_last = cf_bundle.steps[-1].output_data if cf_bundle.steps else None
        b_tools = sum(1 for s in baseline.steps if s.kind in {"effect", "tool"})
        c_tools = sum(1 for s in cf_bundle.steps if s.kind in {"effect", "tool"})
        diff = CounterfactualDiff(
            baseline_execution_id=baseline.execution_id,
            counterfactual_id=counterfactual_id,
            fork_at_step=fork_idx,
            diverged_at_step=diverged_at,
            baseline_status=baseline.status,
            counterfactual_status=cf_bundle.status,
            output_changed=(b_last != c_last),
            tool_calls_delta=c_tools - b_tools,
            token_delta=(tot_in + tot_out) - (baseline.total_tokens_in + baseline.total_tokens_out),
            cost_delta_usd=round(tot_cost - baseline.total_cost_usd, 8),
            step_diffs=tuple(step_diffs),
        )
        return cf_bundle, diff


async def fork_execution_live(
    execution_id: str,
    *,
    store: Any,
    fork_at_step: int = 0,
    override_tool_results: dict[str | int, Any] | None = None,
    override_model: str | None = None,
    override_prompt: str | None = None,
    override_params: dict[str, Any] | None = None,
    step_executor: Callable[[TrajectoryStep, dict[str, Any]], Any] | None = None,
    mode: Literal["replay", "continue"] = "replay",
    activator: Callable[[str, dict[str, Any]], Any] | None = None,
    actor: dict[str, Any] | None = None,
    sandbox_backend: Any = None,
    sandbox_snapshot_id: str | None = None,
    on_sandbox_forked: Callable[[Any], None] | None = None,
) -> dict[str, Any]:
    """Create a branched child execution record and run offline counterfactual replay or live continuation."""
    import asyncio
    from openprogram.runtime.execution.trajectory import export_execution_trajectory

    if mode not in {"replay", "continue"}:
        raise ValueError(f"invalid fork mode: {mode!r}; expected 'replay' or 'continue'")

    baseline_exec = await asyncio.to_thread(store.get_execution, execution_id)
    if baseline_exec is None:
        raise KeyError(f"execution not found: {execution_id}")
    baseline = await asyncio.to_thread(export_execution_trajectory, store, execution_id, include_audit=False)
    step_idx = max(0, int(fork_at_step))
    ckpt_id: str | None = None
    if baseline.checkpoints and step_idx < len(baseline.checkpoints):
        ckpt = baseline.checkpoints[step_idx]
        if isinstance(ckpt, dict) and ckpt.get("checkpoint_id"):
            ckpt_id = str(ckpt["checkpoint_id"])
    if ckpt_id is None:
        ckpt_id = getattr(baseline_exec, "checkpoint_head_id", None) or getattr(baseline_exec, "source_checkpoint_id", None)

    actor_payload = dict(actor) if isinstance(actor, dict) and actor else {"speaker_id": "runtime/counterfactual"}
    resolved_snap_id = await asyncio.to_thread(
        _resolve_sandbox_snapshot_id,
        execution_id,
        ckpt_id,
        sandbox_snapshot_id,
    )

    if mode == "continue":
        if not ckpt_id:
            raise ValueError("checkpoint_required: no checkpoint available to continue from")
        overrides_payload: dict[str, Any] = {
            "fork_at_step": step_idx,
            "override_tool_results": dict(override_tool_results or {}),
            "override_params": dict(override_params or {}),
        }
        if override_model is not None:
            overrides_payload["model"] = override_model
        if override_prompt is not None:
            overrides_payload["prompt"] = override_prompt
        if resolved_snap_id is not None:
            overrides_payload["sandbox_snapshot_id"] = resolved_snap_id

        def _create_continue_branch():
            child = store.create_execution(
                session_id=baseline_exec.session_id,
                revision_id=baseline_exec.revision_id,
                parent_execution_id=execution_id,
                source_checkpoint_id=ckpt_id,
            )
            sandbox_fork_summary: dict[str, Any] | None = None
            forked_backend: Any = None
            if sandbox_backend is not None and hasattr(sandbox_backend, "fork"):
                forked_backend, sandbox_fork_summary = _fork_sandbox_sync(
                    sandbox_backend,
                    resolved_snap_id,
                    child.execution_id,
                    ckpt_id,
                )
                overrides_payload["sandbox_fork"] = sandbox_fork_summary
            cloned = (
                store.clone_execution_input(
                    source_execution_id=execution_id,
                    child_execution_id=child.execution_id,
                    overrides=overrides_payload,
                )
                if hasattr(store, "clone_execution_input")
                else {"cloned": False, "overrides": overrides_payload}
            )
            audit_payload: dict[str, Any] = {
                "mode": "continue",
                "baseline_execution_id": execution_id,
                "fork_at_step": step_idx,
                "source_checkpoint_id": ckpt_id,
                "override_model": override_model,
            }
            if resolved_snap_id is not None:
                audit_payload["sandbox_snapshot_id"] = resolved_snap_id
            if sandbox_fork_summary is not None:
                audit_payload["sandbox_fork"] = sandbox_fork_summary
            store.append_audit_event(
                execution_id=child.execution_id,
                actor=actor_payload,
                action="execution.branched",
                result="queued",
                surface="runtime",
                payload=audit_payload,
            )
            return child, cloned, forked_backend, sandbox_fork_summary

        branch_exec, cloned_input, forked_backend, sandbox_fork_summary = await asyncio.to_thread(_create_continue_branch)
        if forked_backend is not None and on_sandbox_forked is not None:
            on_sandbox_forked(forked_backend)
        out: dict[str, Any] = {
            "branch_execution_id": branch_exec.execution_id,
            "baseline_execution_id": execution_id,
            "session_id": branch_exec.session_id,
            "fork_at_step": step_idx,
            "source_checkpoint_id": ckpt_id,
            "mode": "continue",
            "status": "queued",
            "continuation_ready": True,
            "cloned_input": cloned_input,
        }
        if resolved_snap_id is not None:
            out["baseline_sandbox_snapshot_id"] = resolved_snap_id
        if sandbox_fork_summary is not None:
            out["sandbox_fork"] = sandbox_fork_summary
        if activator is not None:
            act_res = activator(branch_exec.execution_id, cloned_input)
            if inspect.isawaitable(act_res):
                act_res = await act_res
            out["status"] = "running"
            out["continuation"] = act_res
        return out

    override = CounterfactualOverride(
        fork_at_step=step_idx,
        override_tool_results=dict(override_tool_results or {}),
        override_model=override_model,
        override_prompt=override_prompt,
        override_params=dict(override_params or {}),
    )
    cf_bundle, diff = await CounterfactualReplayEngine().replay(
        baseline,
        override,
        step_executor=step_executor,
    )

    def _create_branch():
        child = store.create_execution(
            session_id=baseline_exec.session_id,
            revision_id=baseline_exec.revision_id,
            parent_execution_id=execution_id,
            source_checkpoint_id=ckpt_id,
        )
        sandbox_fork_summary: dict[str, Any] | None = None
        forked_backend: Any = None
        if sandbox_backend is not None and hasattr(sandbox_backend, "fork"):
            forked_backend, sandbox_fork_summary = _fork_sandbox_sync(
                sandbox_backend,
                resolved_snap_id,
                child.execution_id,
                ckpt_id,
            )
        audit_payload: dict[str, Any] = {
            "mode": "replay",
            "baseline_execution_id": execution_id,
            "fork_at_step": step_idx,
            "override_model": override_model,
            "diverged_at_step": diff.diverged_at_step,
        }
        if resolved_snap_id is not None:
            audit_payload["sandbox_snapshot_id"] = resolved_snap_id
        if sandbox_fork_summary is not None:
            audit_payload["sandbox_fork"] = sandbox_fork_summary
        store.append_audit_event(
            execution_id=child.execution_id,
            actor=actor_payload,
            action="execution.branched",
            result=cf_bundle.status,
            surface="runtime",
            payload=audit_payload,
        )
        return child, forked_backend, sandbox_fork_summary

    branch_exec, forked_backend, sandbox_fork_summary = await asyncio.to_thread(_create_branch)
    if forked_backend is not None and on_sandbox_forked is not None:
        on_sandbox_forked(forked_backend)
    res_out: dict[str, Any] = {
        "branch_execution_id": branch_exec.execution_id,
        "baseline_execution_id": execution_id,
        "session_id": branch_exec.session_id,
        "fork_at_step": step_idx,
        "source_checkpoint_id": ckpt_id,
        "mode": "replay",
        "status": cf_bundle.status,
        "bundle": cf_bundle.to_dict(),
        "diff": dataclasses.asdict(diff),
    }
    if resolved_snap_id is not None:
        res_out["baseline_sandbox_snapshot_id"] = resolved_snap_id
    if sandbox_fork_summary is not None:
        res_out["sandbox_fork"] = sandbox_fork_summary
    return res_out


__all__ = [
    "CounterfactualDiff",
    "CounterfactualOverride",
    "CounterfactualReplayEngine",
    "StepDiff",
    "fork_execution_live",
]
