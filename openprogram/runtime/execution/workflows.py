"""Typed Durable Workflows v2: schema validation, retries, signals, and Saga compensation."""
from __future__ import annotations

import asyncio
import dataclasses
import hashlib
import inspect
import logging
import math
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Literal, Sequence

from openprogram.runtime.execution.recovery.effects import (
    EffectClassification,
    EffectConflict,
    EffectRecord,
    EffectStatus,
    EffectStore,
)

_log = logging.getLogger(__name__)


def _is_pydantic_model(tp: Any) -> bool:
    return isinstance(tp, type) and hasattr(tp, "model_validate") and hasattr(tp, "model_dump")


def _validate_typed(value: Any, model: Any) -> Any:
    if model is None:
        return value
    if _is_pydantic_model(model):
        return value if isinstance(value, model) else model.model_validate(value)
    if dataclasses.is_dataclass(model):
        if isinstance(value, model):
            return value
        if isinstance(value, dict):
            return model(**value)
        raise TypeError(f"cannot coerce {type(value).__name__} to dataclass {model.__name__}")
    if isinstance(model, type) and not isinstance(value, model):
        raise TypeError(f"expected {model.__name__}, got {type(value).__name__}")
    return value


def _to_json_value(value: Any) -> Any:
    if hasattr(value, "model_dump"):
        return value.model_dump(mode="json")
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return dataclasses.asdict(value)
    return value


@dataclass(frozen=True)
class RetryPolicy:
    max_attempts: int = 3
    initial_delay_s: float = 0.05
    backoff_factor: float = 2.0
    max_delay_s: float = 5.0
    retryable: tuple[type[BaseException], ...] = (Exception,)

    def delay_for(self, attempt_index: int) -> float:
        raw = self.initial_delay_s * (self.backoff_factor ** max(0, attempt_index))
        return min(self.max_delay_s, max(0.0, raw))


@dataclass(frozen=True)
class StepDefinition:
    name: str
    fn: Callable[[Any], Any]
    input_model: Any = None
    output_model: Any = None
    retry: RetryPolicy | None = None
    timeout_s: float | None = None
    compensate: Callable[[Any, Any], Any] | None = None
    classification: EffectClassification = EffectClassification.IDEMPOTENT
    depends_on: tuple[str, ...] = ()
    when: Callable[[dict[str, Any]], Any] | None = None
    cache_ttl_s: float | None = None
    cache_key_fn: Callable[[Any], Any] | None = None


class WorkflowSuspended(Exception):
    """Raised when a workflow pauses waiting for a durable external signal."""

    def __init__(self, signal_key: str, step_name: str) -> None:
        super().__init__(f"workflow suspended at step {step_name!r} awaiting signal {signal_key!r}")
        self.signal_key = signal_key
        self.step_name = step_name


class WorkflowCancelled(Exception):
    """Raised when a workflow execution is cooperatively or forcefully cancelled."""

    def __init__(self, reason: str = "cancelled") -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class WorkflowRunResult:
    execution_id: str
    status: Literal["completed", "suspended", "failed", "compensated", "cancelled"]
    outputs: dict[str, Any] = field(default_factory=dict)
    compensated_steps: tuple[str, ...] = ()
    skipped_steps: tuple[str, ...] = ()
    suspended_signal: str | None = None
    error: str | None = None
    compensation_errors: tuple[str, ...] = ()


@dataclass
class _CommittedStep:
    step: StepDefinition
    effect_id: str
    typed_input: Any
    typed_output: Any


MAX_CHILD_WORKFLOW_DEPTH = 16


class DurableWorkflowRuntime:
    """Executes typed DAG/sequential/parallel steps backed by :class:`EffectStore`."""

    def __init__(
        self,
        effects: EffectStore,
        *,
        execution_id: str,
        attempt_id: str,
        sleep_fn: Callable[[float], Awaitable[None]] | None = None,
        step_namespace: str = "",
        timer_scheduler: Callable[[str, float, dict[str, Any] | None], Any] | None = None,
        clock: Callable[[], float] = time.time,
        workflow_name: str = "",
        workspace_id: str = "default",
        step_cache: Any | None = None,
        child_runner: Callable[..., Awaitable[Any]] | None = None,
        cancel_check: Callable[[], bool] | None = None,
        inspect_mode: bool = False,
        depth: int = 0,
    ) -> None:
        self.effects = effects
        self.execution_id = execution_id
        self.attempt_id = attempt_id
        self._sleep_fn = sleep_fn or asyncio.sleep
        self._step_namespace = str(step_namespace or "")
        self._timer_scheduler = timer_scheduler
        self._clock = clock
        self._workflow_name = str(workflow_name or "").strip() or "default"
        self._workspace_id = str(workspace_id or "default").strip() or "default"
        self._step_cache = step_cache
        self._child_runner = child_runner
        self._cancel_check = cancel_check
        self._inspect_mode = bool(inspect_mode)
        self._depth = max(0, int(depth))
        committed = self.effects.list_committed_for_execution(self.execution_id)
        self._preexisting_keys = frozenset(r.idempotency_key for r in committed if r.idempotency_key)
        # An explicit fork inherits its completed ancestors with their original inputs.
        self._forked_steps = {
            r.idempotency_key: r.metadata for r in committed if r.metadata.get("forked_from")
        }

    def _is_cancelled(self) -> bool:
        try:
            return bool(self._cancel_check and self._cancel_check())
        except Exception:
            return False

    def _check_cancelled(self) -> None:
        if self._is_cancelled():
            raise WorkflowCancelled("workflow execution cancelled")

    def _step_ids(self, key: str) -> tuple[str, str]:
        ns = f"{self._step_namespace}:" if self._step_namespace else ""
        idem_key = f"wf:{self.execution_id}:{ns}{key}"
        eff_id = f"wf_{hashlib.sha256(idem_key.encode('utf-8')).hexdigest()[:16]}_{uuid.uuid4().hex[:8]}"
        return eff_id, idem_key

    async def _invoke(self, fn: Callable[..., Any], *args: Any, timeout_s: float | None = None) -> Any:
        async def _call():
            if inspect.iscoroutinefunction(fn) or inspect.iscoroutinefunction(getattr(fn, "__call__", None)):
                return await fn(*args)
            res = await asyncio.to_thread(fn, *args)
            if inspect.isawaitable(res):
                return await res
            return res

        if timeout_s is not None:
            return await asyncio.wait_for(_call(), timeout=float(timeout_s))
        return await _call()

    async def _run_step_with_tracking(
        self,
        step: StepDefinition,
        raw_input: Any = None,
        *,
        step_key: str | None = None,
    ) -> tuple[Any, _CommittedStep | None]:
        from openprogram.state.step_cache import canonical_input_hash

        self._check_cancelled()
        typed_in = _validate_typed(raw_input, step.input_model)
        key = step_key or step.name
        effect_id, idem_key = self._step_ids(key)

        # Registration compares identity and returns the winning record atomically.
        # A separate lookup followed by an unconditional invocation races another owner.
        rec = self.effects.register(
            effect_id=effect_id,
            execution_id=self.execution_id,
            attempt_id=self.attempt_id,
            action_id=f"step:{step.name}",
            classification=step.classification,
            idempotency_key=idem_key,
            metadata=self._forked_steps.get(idem_key) or {
                "step": step.name, "key": key, "input_hash": canonical_input_hash(_to_json_value(typed_in)),
            },
        )
        if rec.status is EffectStatus.COMMITTED:
            if step.compensate is not None:
                rollback = self.effects.find_by_idempotency_key(self.execution_id, f"rollback:{rec.effect_id}")
                if rollback is not None:
                    raise EffectConflict("rollback_started", f"step {step.name!r} entered compensation")
            if rec.receipt.get("step") != step.name or "output" not in rec.receipt:
                raise EffectConflict("receipt_invalid", f"missing output receipt for step {step.name!r}")
            typed_out = _validate_typed(rec.receipt["output"], step.output_model)
            return typed_out, _CommittedStep(step, rec.effect_id, typed_in, typed_out)
        if rec.status is EffectStatus.COMPENSATED:
            raise EffectConflict("already_compensated", f"workflow step {step.name!r} was already compensated")
        if rec.status is not EffectStatus.PLANNED and not rec.classification.repeatable:
            raise EffectConflict(
                "nonrepeatable_uncertain",
                f"cannot repeat {rec.classification.value} step {step.name!r} in state {rec.status.value}",
            )

        cache_store = None
        cache_input_hash: str | None = None
        if (
            rec.classification.repeatable
            and rec.status is EffectStatus.PLANNED
            and not isinstance(step.cache_ttl_s, bool)
            and isinstance(step.cache_ttl_s, (int, float))
            and math.isfinite(float(step.cache_ttl_s))
            and float(step.cache_ttl_s) > 0.0
        ):
            from openprogram.state.step_cache import get_workflow_step_cache_store

            cache_store = self._step_cache or get_workflow_step_cache_store()
            key_src = step.cache_key_fn(typed_in) if callable(step.cache_key_fn) else typed_in
            cache_input_hash = canonical_input_hash(_to_json_value(key_src))
            hit, cached_val = cache_store.get(
                self._workspace_id, self._workflow_name, step.name, cache_input_hash, now=float(self._clock()),
            )
            if hit:
                typed_out = _validate_typed(cached_val, step.output_model)
                self._check_cancelled()
                rec = self.effects.mark_dispatched(rec.effect_id, expected_status=EffectStatus.PLANNED)
                self.effects.resolve(
                    rec.effect_id,
                    expected_status=rec.status,
                    outcome=EffectStatus.COMMITTED,
                    receipt={"step": step.name, "output": _to_json_value(typed_out), "cache_hit": True},
                )
                return typed_out, _CommittedStep(step, rec.effect_id, typed_in, typed_out)

        self._check_cancelled()
        if rec.status is EffectStatus.PLANNED:
            rec = self.effects.mark_dispatched(rec.effect_id, expected_status=EffectStatus.PLANNED)

        from openprogram.runtime.events.bus import emit_safe

        event = {"execution_id": self.execution_id, "step_id": key, "step_name": step.name}
        emit_safe("workflow.step.started", "workflow", event)
        try:
            raw_out = await self._invoke_step(step, typed_in)
            typed_out = _validate_typed(raw_out, step.output_model)
            self.effects.resolve(
                rec.effect_id,
                expected_status=rec.status,
                outcome=EffectStatus.COMMITTED,
                receipt={"step": step.name, "output": _to_json_value(typed_out)},
            )
        except WorkflowSuspended:
            raise
        except BaseException as exc:
            self._record_interruption(rec, exc)
            emit_safe("workflow.step.failed", "workflow", {**event, "error": type(exc).__name__})
            raise

        if cache_store is not None and cache_input_hash is not None and step.cache_ttl_s is not None:
            try:
                cache_store.put(
                    self._workspace_id,
                    self._workflow_name,
                    step.name,
                    cache_input_hash,
                    _to_json_value(typed_out),
                    ttl_s=float(step.cache_ttl_s),
                    now=float(self._clock()),
                )
            except Exception:
                _log.debug("failed populating step cache for %s:%s", self._workflow_name, step.name, exc_info=True)
        emit_safe("workflow.step.completed", "workflow", event)
        return typed_out, _CommittedStep(step, rec.effect_id, typed_in, typed_out)

    async def _invoke_step(self, step: StepDefinition, typed_in: Any) -> Any:
        policy = step.retry or RetryPolicy(max_attempts=1)
        attempts = max(1, policy.max_attempts) if step.classification.repeatable else 1
        for attempt_idx in range(attempts):
            self._check_cancelled()
            try:
                return await self._invoke(step.fn, typed_in, timeout_s=step.timeout_s)
            except (WorkflowSuspended, WorkflowCancelled, asyncio.CancelledError):
                raise
            except policy.retryable:
                if attempt_idx + 1 >= attempts:
                    raise
                delay = policy.delay_for(attempt_idx)
                if delay > 0:
                    await self._sleep_fn(delay)

    def _record_interruption(self, rec: EffectRecord, exc: BaseException) -> None:
        """Preserve ambiguity, even when an output validator or the receipt write failed."""
        if rec.status is not EffectStatus.DISPATCHED:
            return
        try:
            self.effects.mark_uncertain(
                rec.effect_id, expected_status=rec.status, receipt={"error": type(exc).__name__},
            )
        except EffectConflict:
            # A receipt may have committed before the connection failed. Never undo it.
            current = self.effects.get(rec.effect_id)
            if current is None or current.status is EffectStatus.DISPATCHED:
                raise

    def permits_retry(self, *, new_namespace: bool) -> bool:
        """A new compensation epoch cannot bypass outstanding or committed effects."""
        records = self.effects.list_unresolved(self.execution_id)
        if new_namespace:
            # Compensation reverses a result without changing the original
            # operation's classification. A child needs its original execution ID.
            commits = self.effects.list_committed_for_execution(self.execution_id, include_compensated=True)
            records.extend(record for record in commits if not record.action_id.startswith("rollback:"))
        return all(
            record.classification.repeatable and not (new_namespace and record.action_id.startswith("child:"))
            for record in records
        )

    async def run_step(
        self,
        step: StepDefinition,
        raw_input: Any = None,
        *,
        step_key: str | None = None,
    ) -> Any:
        out, _ = await self._run_step_with_tracking(step, raw_input, step_key=step_key)
        return out

    async def _compensate_once(self, entry: _CommittedStep) -> None:
        """The rollback can itself commit externally before its acknowledgement arrives."""
        undo = entry.step.compensate
        if undo is None:
            return
        rec = self.effects.register(
            effect_id=f"wf_undo_{uuid.uuid4().hex}",
            execution_id=self.execution_id,
            attempt_id=self.attempt_id,
            action_id=f"rollback:{entry.step.name}",
            classification=EffectClassification.NONREPEATABLE,
            idempotency_key=f"rollback:{entry.effect_id}",
            metadata={"effect_id": entry.effect_id},
        )
        if rec.status is not EffectStatus.PLANNED:
            raise EffectConflict("rollback_started", f"compensation already started for {entry.step.name!r}")
        rec = self.effects.mark_dispatched(rec.effect_id, expected_status=rec.status)
        try:
            await self._invoke(undo, entry.typed_input, entry.typed_output)
            self.effects.resolve(
                rec.effect_id, expected_status=rec.status, outcome=EffectStatus.COMMITTED,
                receipt={"effect_id": entry.effect_id},
            )
        except BaseException as exc:
            self._record_interruption(rec, exc)
            raise
        self.effects.compensate(entry.effect_id, receipt={"compensated_step": entry.step.name})

    async def _compensate_all(
        self, committed: list[_CommittedStep],
    ) -> tuple[tuple[str, ...], tuple[str, ...]]:
        compensated: list[str] = []
        comp_errors: list[str] = []
        for entry in reversed(committed):
            if entry.step.compensate is None:
                continue
            try:
                await self._compensate_once(entry)
                compensated.append(entry.step.name)
            except Exception as exc:
                _log.warning("compensation failed for step %s: %s", entry.step.name, exc, exc_info=True)
                comp_errors.append(f"{entry.step.name}: {type(exc).__name__}: {exc}")
        return tuple(compensated), tuple(comp_errors)

    async def run_sequence(self, steps: Sequence[tuple[StepDefinition, Any]]) -> WorkflowRunResult:
        committed: list[_CommittedStep] = []
        outputs: dict[str, Any] = {}
        try:
            for step, raw_in in steps:
                out, record = await self._run_step_with_tracking(step, raw_in)
                outputs[step.name] = out
                if record is not None:
                    committed.append(record)
            return WorkflowRunResult(
                execution_id=self.execution_id,
                status="completed",
                outputs=outputs,
            )
        except WorkflowSuspended as susp:
            return WorkflowRunResult(
                execution_id=self.execution_id,
                status="suspended",
                outputs=outputs,
                suspended_signal=susp.signal_key,
            )
        except WorkflowCancelled:
            return WorkflowRunResult(
                execution_id=self.execution_id,
                status="cancelled",
                outputs=outputs,
            )
        except Exception as exc:
            compensated, comp_errors = await self._compensate_all(committed)
            return WorkflowRunResult(
                execution_id=self.execution_id,
                status="compensated" if compensated else "failed",
                outputs=outputs,
                compensated_steps=compensated,
                error=f"{type(exc).__name__}: {exc}",
                compensation_errors=comp_errors,
            )

    async def run_parallel(
        self,
        steps: Sequence[tuple[StepDefinition, Any]],
        *,
        max_concurrency: int = 8,
    ) -> WorkflowRunResult:
        sem = asyncio.Semaphore(max(1, int(max_concurrency)))
        committed: list[_CommittedStep] = []
        outputs: dict[str, Any] = {}
        susp_seen: list[WorkflowSuspended] = []
        cancel_seen: list[WorkflowCancelled] = []
        err_seen: list[Exception] = []

        async def _worker(step: StepDefinition, raw_in: Any) -> None:
            async with sem:
                try:
                    out, record = await self._run_step_with_tracking(step, raw_in)
                    outputs[step.name] = out
                    if record is not None:
                        committed.append(record)
                except WorkflowCancelled:
                    raise
                except WorkflowSuspended as susp:
                    susp_seen.append(susp)
                except Exception as exc:
                    err_seen.append(exc)

        tasks = [asyncio.create_task(_worker(step, value)) for step, value in steps]
        try:
            await asyncio.gather(*tasks)
        except WorkflowCancelled as exc:
            cancel_seen.append(exc)
        finally:
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
        if cancel_seen or self._is_cancelled():
            return WorkflowRunResult(
                execution_id=self.execution_id,
                status="cancelled",
                outputs=outputs,
            )
        if err_seen:
            compensated, comp_errors = await self._compensate_all(committed)
            return WorkflowRunResult(
                execution_id=self.execution_id,
                status="compensated" if compensated else "failed",
                outputs=outputs,
                compensated_steps=compensated,
                error=f"{type(err_seen[0]).__name__}: {err_seen[0]}",
                compensation_errors=comp_errors,
            )
        if susp_seen:
            return WorkflowRunResult(
                execution_id=self.execution_id,
                status="suspended",
                outputs=outputs,
                suspended_signal=susp_seen[0].signal_key,
            )
        return WorkflowRunResult(
            execution_id=self.execution_id,
            status="completed",
            outputs=outputs,
        )

    def patched(self, change_id: str, *, before_step: str | None = None) -> bool:
        """Persist and return deterministic versioning decision for replay-safe DAG upgrades."""
        cid = str(change_id or "").strip()
        if not cid:
            raise ValueError("change_id must be non-empty")
        effect_id, idem_key = self._step_ids(f"patch:{cid}")
        if not self._inspect_mode:
            existing = self.effects.find_by_idempotency_key(self.execution_id, idem_key)
        else:
            existing = (
                self.effects.find_by_idempotency_key(self.execution_id, idem_key)
                if self.execution_id and self.execution_id != "__inspect__"
                else None
            )
        if existing is not None and existing.status is EffectStatus.COMMITTED:
            return bool(existing.receipt.get("patched", True))

        decision = True
        if before_step:
            _, b_idem = self._step_ids(str(before_step).strip())
            if b_idem in self._preexisting_keys:
                decision = False
        elif self._preexisting_keys:
            decision = False

        if self._inspect_mode:
            return decision

        if existing is None:
            rec = self.effects.register(
                effect_id=effect_id,
                execution_id=self.execution_id,
                attempt_id=self.attempt_id,
                action_id=f"patch:{cid}",
                classification=EffectClassification.IDEMPOTENT,
                idempotency_key=idem_key,
                metadata={"change_id": cid, "before_step": before_step},
            )
        else:
            rec = existing
        if rec.status is EffectStatus.PLANNED:
            rec = self.effects.mark_dispatched(rec.effect_id, expected_status=EffectStatus.PLANNED)
        self.effects.resolve(
            rec.effect_id,
            expected_status=rec.status,
            outcome=EffectStatus.COMMITTED,
            receipt={"change_id": cid, "patched": decision},
        )
        return decision

    def deprecate_patch(self, change_id: str) -> None:
        """Compatibility marker indicating old unpatched code path has been retired."""
        _ = str(change_id or "").strip()

    async def map_step(
        self,
        name: str,
        items: Sequence[Any],
        fn: Callable[[Any], Any],
        *,
        max_concurrency: int = 8,
        max_items: int = 1000,
        retry: RetryPolicy | None = None,
        timeout_s: float | None = None,
        compensate: Callable[[Any, Any], Any] | None = None,
        classification: EffectClassification = EffectClassification.IDEMPOTENT,
    ) -> list[Any]:
        """Fan out over dynamic ``items`` with bounded worker concurrency, compensation & durability."""
        map_name = str(name or "").strip()
        if not map_name:
            raise ValueError("map_step name must be non-empty")
        cap = max(1, int(max_items))
        item_list = list(items)
        if len(item_list) > cap:
            raise ValueError(f"map_step item count {len(item_list)} exceeds max_items={cap}")
        if not item_list:
            return []
        results: list[Any] = [None] * len(item_list)
        committed: list[_CommittedStep] = []
        next_idx = 0
        idx_lock = asyncio.Lock()

        async def _worker() -> None:
            nonlocal next_idx
            while True:
                async with idx_lock:
                    if next_idx >= len(item_list):
                        return
                    cur_i = next_idx
                    next_idx += 1
                self._check_cancelled()
                sdef = StepDefinition(
                    name=f"{map_name}[{cur_i}]",
                    fn=fn,
                    retry=retry,
                    timeout_s=timeout_s,
                    compensate=compensate,
                    classification=classification,
                )
                out, record = await self._run_step_with_tracking(sdef, item_list[cur_i], step_key=f"{map_name}[{cur_i}]")
                results[cur_i] = out
                if record is not None:
                    committed.append(record)

        n_workers = min(max(1, int(max_concurrency)), len(item_list))
        workers = [asyncio.create_task(_worker()) for _ in range(n_workers)]
        try:
            await asyncio.gather(*workers)
        except BaseException as exc:
            for w in workers:
                if not w.done():
                    w.cancel()
            await asyncio.gather(*workers, return_exceptions=True)
            if not isinstance(exc, (WorkflowCancelled, WorkflowSuspended)) and committed:
                await self._compensate_all(committed)
            raise
        return results

    async def run_child_workflow(
        self,
        workflow_name: str,
        input_data: dict[str, Any] | None = None,
        *,
        child_key: str | None = None,
        max_concurrency: int | None = None,
    ) -> dict[str, Any]:
        """Launch and durably await a linked child workflow execution."""
        from openprogram.state.step_cache import canonical_input_hash

        self._check_cancelled()
        if self._depth >= MAX_CHILD_WORKFLOW_DEPTH:
            raise ValueError(
                f"child workflow depth limit exceeded (depth={self._depth}, max={MAX_CHILD_WORKFLOW_DEPTH})"
            )
        if self._child_runner is None:
            raise RuntimeError("run_child_workflow requires WorkflowEngine execution context")
        wf_name = str(workflow_name or "").strip()
        if not wf_name:
            raise ValueError("workflow_name must be non-empty")
        ckey = str(child_key or wf_name).strip()
        effect_id, idem_key = self._step_ids(f"child:{ckey}")
        ns_seed = f"{self._step_namespace}:{ckey}" if self._step_namespace else ckey
        child_eid = f"{self.execution_id}__child_{hashlib.sha256(ns_seed.encode('utf-8')).hexdigest()[:12]}"
        expected_input = canonical_input_hash(dict(input_data or {}))
        rec = self.effects.register(
            effect_id=effect_id,
            execution_id=self.execution_id,
            attempt_id=self.attempt_id,
            action_id=f"child:{wf_name}",
            classification=EffectClassification.IDEMPOTENT,
            idempotency_key=idem_key,
            metadata={
                "child_workflow": wf_name, "child_execution_id": child_eid, "key": ckey,
                "input_hash": expected_input,
            },
        )
        if rec.status is EffectStatus.COMMITTED:
            return self._child_result(rec, child_eid, wf_name)
        if rec.status is EffectStatus.COMPENSATED:
            raise EffectConflict("already_compensated", "child workflow was already compensated")
        self._check_cancelled()
        if rec.status is EffectStatus.PLANNED:
            rec = self.effects.mark_dispatched(rec.effect_id, expected_status=EffectStatus.PLANNED)

        child_rec = await self._child_runner(
            wf_name,
            input_data=dict(input_data or {}),
            parent_execution_id=self.execution_id,
            child_execution_id=child_eid,
            max_concurrency=max_concurrency,
        )
        if (
            getattr(child_rec, "execution_id", None) != child_eid
            or getattr(child_rec, "parent_execution_id", None) != self.execution_id
            or getattr(child_rec, "workflow_name", None) != wf_name
            or canonical_input_hash(getattr(child_rec, "input_data", None)) != expected_input
        ):
            raise EffectConflict("child_mismatch", "child workflow returned a different execution or input")
        cstatus = str(getattr(child_rec, "status", "") or "")
        if cstatus == "suspended":
            raise WorkflowSuspended(signal_key=f"child:{child_eid}", step_name=f"child:{wf_name}")
        if cstatus not in {"completed", "cancelled", "dead_lettered", "failed"}:
            raise EffectConflict("child_incomplete", f"child workflow has no terminal outcome ({cstatus!r})")
        receipt: dict[str, Any] = {"child_execution_id": child_eid, "status": cstatus}
        if cstatus == "completed":
            if not isinstance(getattr(child_rec, "outputs", None), dict):
                raise EffectConflict("receipt_invalid", "child workflow has no output evidence")
            receipt["outputs"] = _to_json_value(child_rec.outputs)
        elif cstatus != "cancelled":
            receipt["error"] = str(getattr(child_rec, "last_error", None) or cstatus)
        # The launch committed even when its child did not finish successfully.
        rec = self.effects.resolve(
            rec.effect_id, expected_status=rec.status, outcome=EffectStatus.COMMITTED, receipt=receipt,
        )
        return self._child_result(rec, child_eid, wf_name)

    @staticmethod
    def _child_result(rec: EffectRecord, child_eid: str, wf_name: str) -> dict[str, Any]:
        if rec.receipt.get("child_execution_id") != child_eid:
            raise EffectConflict("receipt_invalid", "different child workflow execution")
        status = rec.receipt.get("status")
        if status == "cancelled":
            raise WorkflowCancelled(f"child workflow {wf_name!r} ({child_eid}) was cancelled")
        if status in {"dead_lettered", "failed"}:
            raise RuntimeError(f"child workflow {wf_name!r} failed: {rec.receipt.get('error')}")
        if status != "completed" or not isinstance(rec.receipt.get("outputs"), dict):
            raise EffectConflict("receipt_invalid", "missing child workflow receipt")
        return dict(rec.receipt["outputs"])

    async def run_dag(
        self,
        steps: Sequence[StepDefinition | tuple[StepDefinition, Any]],
        *,
        initial_input: Any = None,
        max_concurrency: int = 8,
    ) -> WorkflowRunResult:
        """Execute a validated conditional DAG respecting ``depends_on`` and ``when`` predicates."""
        _UNSET = object()
        normalized: list[tuple[StepDefinition, Any]] = []
        step_map: dict[str, StepDefinition] = {}
        explicit_inputs: dict[str, Any] = {}
        order_index: dict[str, int] = {}

        for idx, item in enumerate(steps):
            if isinstance(item, tuple) and len(item) == 2:
                sdef, exp_in = item
            else:
                sdef, exp_in = item, _UNSET  # type: ignore[assignment]
            if not sdef.name or sdef.name in step_map:
                raise ValueError(f"duplicate or empty DAG step name: {sdef.name!r}")
            step_map[sdef.name] = sdef
            explicit_inputs[sdef.name] = exp_in
            order_index[sdef.name] = idx
            normalized.append((sdef, exp_in))

        if not normalized:
            return WorkflowRunResult(execution_id=self.execution_id, status="completed", outputs={})

        # Validate dependency targets & check cycles via Kahn's algorithm.
        indegree: dict[str, int] = {s.name: 0 for s, _ in normalized}
        dependents: dict[str, list[str]] = {s.name: [] for s, _ in normalized}
        for sdef, _ in normalized:
            for dep in sdef.depends_on:
                if dep not in step_map:
                    raise ValueError(f"step {sdef.name!r} depends on unknown step {dep!r}")
                indegree[sdef.name] += 1
                dependents[dep].append(sdef.name)

        q = [name for name, deg in indegree.items() if deg == 0]
        visited = 0
        rem_deg = dict(indegree)
        while q:
            cur = q.pop(0)
            visited += 1
            for nxt in dependents[cur]:
                rem_deg[nxt] -= 1
                if rem_deg[nxt] == 0:
                    q.append(nxt)
        if visited != len(normalized):
            cycle_nodes = sorted(n for n, d in rem_deg.items() if d > 0)
            raise ValueError(f"workflow DAG contains a cycle involving: {cycle_nodes}")

        sem = asyncio.Semaphore(max(1, int(max_concurrency)))
        committed: list[_CommittedStep] = []
        outputs: dict[str, Any] = {}
        completed: set[str] = set()
        skipped: set[str] = set()
        started: set[str] = set()
        active_tasks: dict[asyncio.Task[Any], str] = {}
        susp_seen: list[WorkflowSuspended] = []
        cancel_seen: list[WorkflowCancelled] = []
        err_seen: list[BaseException] = []

        from openprogram.runtime.events.bus import emit_safe

        def _upstream_outputs(sdef: StepDefinition) -> dict[str, Any]:
            # Completion order can change when a worker recovers from receipts.
            # Only the declared ancestors are guaranteed to precede this step.
            pending = list(sdef.depends_on)
            ancestors: set[str] = set()
            while pending:
                name = pending.pop()
                if name not in ancestors:
                    ancestors.add(name)
                    pending.extend(step_map[name].depends_on)
            return {name: outputs[name] for name in sorted(ancestors, key=order_index.__getitem__)}

        async def _exec_node(sdef: StepDefinition) -> tuple[str, Any, _CommittedStep | None]:
            async with sem:
                exp = explicit_inputs[sdef.name]
                if exp is not _UNSET:
                    raw_in = exp
                elif sdef.depends_on:
                    raw_in = {
                        "input": initial_input,
                        "deps": {d: outputs[d] for d in sdef.depends_on},
                        "outputs": _upstream_outputs(sdef),
                    }
                else:
                    raw_in = initial_input
                out, record = await self._run_step_with_tracking(sdef, raw_in)
                return sdef.name, out, record

        def _commit_skipped_step(sdef: StepDefinition) -> None:
            effect_id, idem_key = self._step_ids(sdef.name)
            existing = self.effects.find_by_idempotency_key(self.execution_id, idem_key)
            if existing is None:
                rec = self.effects.register(
                    effect_id=effect_id,
                    execution_id=self.execution_id,
                    attempt_id=self.attempt_id,
                    action_id=f"step:{sdef.name}",
                    classification=EffectClassification.IDEMPOTENT,
                    idempotency_key=idem_key,
                    metadata={"step": sdef.name, "key": sdef.name, "skipped": True},
                )
                rec = self.effects.mark_dispatched(rec.effect_id, expected_status=EffectStatus.PLANNED)
                self.effects.resolve(
                    rec.effect_id,
                    expected_status=rec.status,
                    outcome=EffectStatus.COMMITTED,
                    receipt={"step": sdef.name, "output": None, "skipped": True},
                )

        async def _eval_when(sdef: StepDefinition) -> bool:
            assert sdef.when is not None
            snap = _upstream_outputs(sdef)
            if inspect.iscoroutinefunction(sdef.when) or inspect.iscoroutinefunction(getattr(sdef.when, "__call__", None)):
                res = await sdef.when(snap)
            else:
                res = await asyncio.to_thread(sdef.when, snap)
                if inspect.isawaitable(res):
                    res = await res
            return bool(res)

        async def _schedule_ready() -> None:
            while len(completed) + len(skipped) < len(normalized):
                self._check_cancelled()
                dispatched_any = False
                ready = [
                    sdef
                    for sdef, _ in normalized
                    if sdef.name not in started
                    and sdef.name not in completed
                    and sdef.name not in skipped
                    and all(d in completed or d in skipped for d in sdef.depends_on)
                ]
                if not ready:
                    break
                for sdef in ready:
                    _, idem_key = self._step_ids(sdef.name)
                    existing = await asyncio.to_thread(
                        self.effects.find_by_idempotency_key,
                        self.execution_id,
                        idem_key,
                    )
                    if (
                        existing is not None
                        and existing.status is EffectStatus.COMMITTED
                        and existing.receipt.get("skipped")
                    ):
                        skipped.add(sdef.name)
                        outputs[sdef.name] = None
                        dispatched_any = True
                        continue
                    if existing is None and sdef.when is not None:
                        try:
                            cond_ok = await _eval_when(sdef)
                        except WorkflowCancelled as canc:
                            cancel_seen.append(canc)
                            return
                        except Exception as wexc:
                            err_seen.append(wexc)
                            return
                        if not cond_ok:
                            await asyncio.to_thread(_commit_skipped_step, sdef)
                            skipped.add(sdef.name)
                            outputs[sdef.name] = None
                            emit_safe(
                                "workflow.step.skipped",
                                "workflow",
                                {"execution_id": self.execution_id, "step_name": sdef.name},
                            )
                            dispatched_any = True
                            continue
                    started.add(sdef.name)
                    t = asyncio.create_task(_exec_node(sdef))
                    active_tasks[t] = sdef.name
                    dispatched_any = True
                if not dispatched_any or active_tasks:
                    if not dispatched_any:
                        break
                    more_skippable = [
                        s
                        for s, _ in normalized
                        if s.name not in started
                        and s.name not in completed
                        and s.name not in skipped
                        and all(d in completed or d in skipped for d in s.depends_on)
                    ]
                    if not more_skippable:
                        break

        try:
            await _schedule_ready()
            while active_tasks and not err_seen and not cancel_seen:
                done, _ = await asyncio.wait(
                    set(active_tasks.keys()),
                    return_when=asyncio.FIRST_COMPLETED,
                )
                for task in done:
                    active_tasks.pop(task, None)
                    try:
                        sname, out, record = task.result()
                    except WorkflowCancelled as canc:
                        cancel_seen.append(canc)
                        continue
                    except asyncio.CancelledError as canc_err:
                        if self._is_cancelled():
                            cancel_seen.append(WorkflowCancelled("cancelled"))
                            continue
                        err_seen.append(canc_err)
                        continue
                    except WorkflowSuspended as susp:
                        susp_seen.append(susp)
                        continue
                    except BaseException as exc:
                        err_seen.append(exc)
                        continue
                    completed.add(sname)
                    outputs[sname] = out
                    if record is not None:
                        committed.append(record)

                if cancel_seen or self._is_cancelled():
                    break
                if err_seen:
                    break
                if susp_seen and not active_tasks:
                    break
                if not susp_seen:
                    await _schedule_ready()
        except WorkflowCancelled as canc:
            cancel_seen.append(canc)
        finally:
            if active_tasks:
                for t in list(active_tasks.keys()):
                    t.cancel()
                await asyncio.gather(*active_tasks.keys(), return_exceptions=True)
                active_tasks.clear()

        if cancel_seen or self._is_cancelled():
            return WorkflowRunResult(
                execution_id=self.execution_id,
                status="cancelled",
                outputs=outputs,
                skipped_steps=tuple(sorted(skipped)),
            )
        if err_seen:
            compensated, comp_errors = await self._compensate_all(committed)
            return WorkflowRunResult(
                execution_id=self.execution_id,
                status="compensated" if compensated else "failed",
                outputs=outputs,
                compensated_steps=compensated,
                skipped_steps=tuple(sorted(skipped)),
                error=f"{type(err_seen[0]).__name__}: {err_seen[0]}",
                compensation_errors=comp_errors,
            )
        if susp_seen:
            return WorkflowRunResult(
                execution_id=self.execution_id,
                status="suspended",
                outputs=outputs,
                skipped_steps=tuple(sorted(skipped)),
                suspended_signal=susp_seen[0].signal_key,
            )
        return WorkflowRunResult(
            execution_id=self.execution_id,
            status="completed",
            outputs=outputs,
            skipped_steps=tuple(sorted(skipped)),
        )

    def deliver_signal(self, signal_key: str, payload: Any = None) -> EffectRecord:
        """Persist an external signal durably so suspended/resumed steps consume it."""
        effect_id, idem_key = self._step_ids(f"signal:{signal_key}")
        existing = self.effects.find_by_idempotency_key(self.execution_id, idem_key)
        if existing is not None:
            if existing.status is EffectStatus.COMMITTED:
                return existing
            rec = existing
        else:
            rec = self.effects.register(
                effect_id=effect_id,
                execution_id=self.execution_id,
                attempt_id=self.attempt_id,
                action_id=f"signal:{signal_key}",
                classification=EffectClassification.IDEMPOTENT,
                idempotency_key=idem_key,
                metadata={"signal_key": signal_key},
            )
        if rec.status is EffectStatus.PLANNED:
            rec = self.effects.mark_dispatched(rec.effect_id, expected_status=EffectStatus.PLANNED)
        return self.effects.resolve(
            rec.effect_id,
            expected_status=rec.status,
            outcome=EffectStatus.COMMITTED,
            receipt={"signal_key": signal_key, "payload": _to_json_value(payload)},
        )

    async def wait_for_signal(self, signal_key: str, *, step_name: str = "wait_for_signal") -> Any:
        """Return durable signal payload if already delivered, else suspend cleanly."""
        _, idem_key = self._step_ids(f"signal:{signal_key}")
        existing = self.effects.find_by_idempotency_key(self.execution_id, idem_key)
        if existing is not None and existing.status is EffectStatus.COMMITTED:
            return existing.receipt.get("payload")
        raise WorkflowSuspended(signal_key=signal_key, step_name=step_name)

    async def sleep(
        self,
        duration_s: float,
        *,
        key: str = "sleep",
        payload: dict[str, Any] | None = None,
        step_name: str = "sleep",
    ) -> Any:
        """Durable replay-safe sleep backed by persisted workflow timers across worker restarts."""
        signal_key = f"timer:{key}"
        _, idem_key = self._step_ids(f"signal:{signal_key}")
        existing = self.effects.find_by_idempotency_key(self.execution_id, idem_key)
        if existing is not None and existing.status is EffectStatus.COMMITTED:
            return existing.receipt.get("payload")
        now = float(self._clock())
        dur = max(0.0, float(duration_s))
        extra = dict(payload or {})
        if dur <= 0.0:
            rec = self.deliver_signal(
                signal_key,
                payload={"slept_s": 0.0, "woke_at": now, **extra},
            )
            return rec.receipt.get("payload")
        if self._timer_scheduler is not None:
            wake_at = now + dur
            self._timer_scheduler(signal_key, wake_at, extra)
            raise WorkflowSuspended(signal_key=signal_key, step_name=step_name)
        await self._sleep_fn(dur)
        woke = float(self._clock())
        rec = self.deliver_signal(
            signal_key,
            payload={"slept_s": dur, "woke_at": woke, **extra},
        )
        return rec.receipt.get("payload")


__all__ = [
    "DurableWorkflowRuntime",
    "RetryPolicy",
    "StepDefinition",
    "WorkflowCancelled",
    "WorkflowRunResult",
    "WorkflowSuspended",
]
