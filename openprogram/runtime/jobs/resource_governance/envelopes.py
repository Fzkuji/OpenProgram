"""Subagent permissions, operation counts and deadlines on the Job budget tree."""
from __future__ import annotations

import json
import time
from dataclasses import dataclass
from decimal import Decimal
from typing import TYPE_CHECKING

from openprogram.runtime.jobs.resource_governance.limits import (
    JOB_LIMIT_FIELDS,
    ResourceLimits,
    ResolvedResourceLimits,
    _less_or_equal,
)
from openprogram.runtime.jobs.resource_governance.usage import _job_scope_chain, _microusd_text, _smallest

if TYPE_CHECKING:
    from openprogram.state.subagent_envelope import SubagentEnvelopeTracker


def local_constraints(job_id: str, resolved: ResolvedResourceLimits) -> tuple[ResourceLimits, dict]:
    """Freeze explicit limits even when a mutable session limit is tighter."""
    from openprogram.state.subagent_envelope import current_subagent_envelope, get_envelope_tracker

    local = {
        name: field.effective for name, field in resolved.fields.items()
        if field.source == "job" and name in JOB_LIMIT_FIELDS
    }
    tracker = get_envelope_tracker(job_id) or current_subagent_envelope()
    if tracker is None:
        return ResourceLimits.from_mapping(local), {}

    env = tracker.envelope
    cost = env.max_cost_usd
    caps = {
        "max_total_tokens": env.max_tokens,
        "max_cost_usd": _microusd_text(int(Decimal(str(cost)) * 1_000_000)) if cost is not None else None,
    }
    for name, value in caps.items():
        if value is not None and (local.get(name) is None or _less_or_equal(value, local[name])):
            local[name] = value
    remaining = tracker.remaining_wall_seconds()
    return ResourceLimits.from_mapping(local), {
        "subagent_envelope_json": json.dumps(env.to_dict(), separators=(",", ":")),
        "wall_deadline": time.time() + remaining if remaining is not None else None,
    }


@dataclass(frozen=True)
class ClaimedBudget:
    runtime_seconds: float | None
    idle_seconds: float | None
    ancestors: tuple[str, ...]
    tracker: SubagentEnvelopeTracker | None


class EnvelopeOperations:
    def activate_job_budget(self, job_id: str, lease_generation: int) -> ClaimedBudget:
        """Read one consistent snapshot and restore constraints before starting a driver."""
        tables = self._read()
        with tables.tables.lock:
            admission = self._admission(tables, job_id, lease_generation=lease_generation)
            if not admission or (
                admission["state"] != "live" and not (
                    admission["state"] == "queued" and admission["borrowed_parent_job_id"]
                    and admission["owner_instance_id"] and not admission["reason_code"]
                )
            ):
                raise RuntimeError("Job claim is no longer active")
            chain = [
                row for row in _job_scope_chain(self.ledger, tables, job_id)
                if row["scope_kind"] == "job"
            ]
        tracker = self._bind_envelope(job_id, lease_generation, chain)
        runtime = _smallest(chain, "max_runtime_seconds")
        remaining = tracker.remaining_wall_seconds() if tracker is not None else None
        if remaining is not None:
            runtime = remaining if runtime is None else min(runtime, remaining)
        return ClaimedBudget(
            runtime, _smallest(chain, "idle_timeout_seconds"),
            tuple(row["job_id"] for row in chain[1:]), tracker,
        )

    def _bind_envelope(
        self, job_id: str, lease_generation: int, chain: list[dict],
    ) -> SubagentEnvelopeTracker | None:
        from openprogram.state.subagent_envelope import (
            SubagentBudgetEnvelope,
            SubagentEnvelopeTracker,
            get_envelope_tracker,
            narrow_envelope,
            register_envelope_tracker,
        )

        envelope = None
        limits = {"turn": [], "tool": []}
        for row in chain:
            raw = row.get("subagent_envelope_json")
            if not raw:
                continue
            item = SubagentBudgetEnvelope.from_dict(json.loads(raw))
            envelope = narrow_envelope(item, envelope)
            for operation, maximum in (("turn", item.max_turns), ("tool", item.max_tool_calls)):
                if maximum is not None:
                    limits[operation].append((row["budget_scope_id"], maximum))
        if envelope is None:
            return None

        tracker = get_envelope_tracker(job_id)
        if tracker is None or tracker.finished or tracker.lease_generation not in (None, lease_generation):
            tracker = SubagentEnvelopeTracker(envelope, execution_id=job_id)

        def authorize(operation: str) -> str | None:
            """Check the entire path before making any debit. Denials write nothing."""
            counter = "turns_used" if operation == "turn" else "tool_calls_used"
            field = "max_turns" if operation == "turn" else "max_tool_calls"
            with self._write() as current:
                admission = self._admission(current, job_id, lease_generation=lease_generation)
                if not self.ledger.permits_reservation(current, admission):
                    return "Job claim is no longer active"
                for scope_id, maximum in limits[operation]:
                    scope = current.get("budget_scopes", scope_id)
                    if scope is None:
                        return "Job budget is unavailable"
                    if scope[counter] >= maximum:
                        return f"{field} ({maximum}) reached"
                for scope_id, _ in limits[operation]:
                    current.update(
                        "budget_scopes", {counter: lambda row: row[counter] + 1},
                        budget_scope_id=scope_id,
                    )
            return None

        tracker.bind_claim(
            envelope=envelope,
            lease_generation=lease_generation,
            authorize=authorize,
            turns_used=chain[0]["turns_used"],
            tool_calls_used=chain[0]["tool_calls_used"],
            wall_deadline=_smallest(chain, "wall_deadline"),
        )
        register_envelope_tracker(job_id, tracker)
        return tracker
