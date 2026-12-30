"""JobRunner borrowed operations."""
from __future__ import annotations
from openprogram.runtime.jobs.runner import shared


class BorrowedOperations:
    def can_borrow_current_claim(self, session_id: str) -> bool:
        return self._current_borrowable_claim(session_id) is not None


    def _current_borrowable_claim(
        self, session_id: str,
    ) -> tuple[str, str, int, str] | None:
        inherited = shared._borrowed_claim.get()
        if inherited is not None:
            return inherited if inherited[3] == session_id else None
        if shared._current_job_runner.get() is not self:
            return None
        parent_job_id = shared._current_job_id.get()
        if not parent_job_id:
            return None
        parent = shared._store_load(session_id, parent_job_id)
        if parent is None or parent.parent_session_id != session_id:
            return None
        with self._lock:
            info = self._jobs.get(parent_job_id)
            generation = info.get("lease_generation") if info else None
        if generation is None:
            fence = self._governor.admission_fence(parent_job_id)
            if fence is not None and fence[0] == self._instance_id:
                generation = fence[1]
        if generation is None:
            return None
        return (
            parent_job_id, self._instance_id, int(generation), session_id,
        )


    def _run_borrowed_job(
        self,
        job: shared.Job,
        claim: tuple[str, str, int, str],
    ) -> None:
        """Execute a sync child inline under its same-session parent fence."""
        self._run_borrowed_canonical(job, claim)


    def _run_borrowed_canonical(
        self,
        job: shared.Job,
        claim: tuple[str, str, int, str],
    ) -> None:
        """Run a borrowed child through the same canonical Agent owner."""
        parent_job_id, owner_instance_id, lease_generation, session_id = claim
        if not self._governor.start_borrowed_job(
            job.id,
            parent_job_id=parent_job_id,
            owner_instance_id=owner_instance_id,
            lease_generation=lease_generation,
        ):
            raise RuntimeError(f"borrowed job {job.id!r} lost its parent fence")
        started_monotonic = self._monotonic()
        done = None
        failure = "error.accounting_unavailable"
        try:
            time_limits = self._claim_time_limits(job.id, lease_generation, started_monotonic)
            if time_limits is None:
                failure = "budget.runtime_exhausted"
                return
            entry, done = self._register_claim(
                job.id, session_id, lease_generation, started_monotonic, time_limits,
                borrowed_parent_job_id=parent_job_id,
            )
            failure = "error.activation_failed"
            activated = self._activate_canonical_execution(job.id, entry["event"])
            if activated is None:
                raise RuntimeError(f"borrowed job {job.id!r} could not activate")
            attempt, _running, binding = activated
            self._register_attempt(entry, attempt, binding)
            failure = None
        finally:
            if failure:
                self._governor.release_borrowed_job(
                    job.id, parent_job_id=parent_job_id, owner_instance_id=owner_instance_id,
                    lease_generation=lease_generation, reason_code=failure,
                )
                if done is not None:
                    self._retire_claim(job.id, done)
        result = None
        try:
            result = binding.handle.done.result()
        finally:
            execution = self._execution_store.get_execution(job.id)
            if execution is not None and execution.status.value in {
                "completed", "cancelled", "failed", "interrupted",
            }:
                projected_status = {
                    "completed": shared.JobStatus.COMPLETED,
                    "cancelled": shared.JobStatus.CANCELLED,
                    "failed": shared.JobStatus.ERRORED,
                    "interrupted": shared.JobStatus.ERRORED,
                }[execution.status.value]
                self._project_canonical_terminal(
                    execution,
                    terminal_fields=shared._terminal_fields(
                        projected_status,
                        execution.reason_code or projected_status.value,
                        head_id=shared._turn_head_id(self._execution_store, job.id, result),
                        result_text=getattr(result, "final_text", None),
                        error=getattr(result, "error", None),
                    ),
                    admission_owner_instance_id=owner_instance_id,
                    admission_lease_generation=lease_generation,
                )
            else:
                self._governor.release_borrowed_job(
                    job.id,
                    parent_job_id=parent_job_id,
                    owner_instance_id=owner_instance_id,
                    lease_generation=lease_generation,
                    reason_code="error.borrowed_owner_lost",
                )
            self._retire_claim(job.id, done)


    def _claim_time_limits(
        self, job_id: str, lease_generation: int, started_monotonic: float,
    ) -> tuple[float | None, float | None] | None:
        """Apply identical time and permission checks to both dispatch paths."""
        budget = self._governor.activate_job_budget(job_id, lease_generation)
        runtime = budget.runtime_seconds
        with self._lock:
            for ancestor_id in budget.ancestors:
                ancestor = self._jobs.get(ancestor_id)
                if ancestor is None or ancestor.get("started_monotonic") is None:
                    continue
                limit = ancestor.get("time_limits", (None, None))[0]
                if limit is not None:
                    remaining = ancestor["started_monotonic"] + float(limit) - started_monotonic
                    runtime = remaining if runtime is None else min(runtime, remaining)
        if runtime is not None and self._monotonic() - started_monotonic >= runtime:
            self._cancel_cascade(
                job_id, reason="runtime budget expired before dispatch",
                root_reason_code="budget.runtime_exhausted",
            )
            return None
        return runtime, budget.idle_seconds


    def _register_claim(
        self, job_id: str, session_id: str, lease_generation: int, started: float,
        time_limits: tuple[float | None, float | None], *, borrowed_parent_job_id: str | None = None,
    ):
        """A driver can issue its first operation before activation returns."""
        with self._lock:
            entry = self._jobs.get(job_id)
            if entry is not None and entry.get("lease_generation") not in (None, lease_generation):
                # A prior attempt can still be finishing its projection.
                # Its completion must not wake or remove the replacement.
                self._done_events.pop(job_id, None)
                entry = None
            if entry is None:
                entry = {
                    "event": shared.threading.Event(), "future": None,
                    "session_id": session_id, "context": shared.contextvars.copy_context(),
                }
                self._jobs[job_id] = entry
            done = self._done_events.setdefault(job_id, shared.threading.Event())
            entry.update(
                started_monotonic=started, last_activity_monotonic=started,
                time_limits=time_limits, lease_generation=lease_generation,
                budget_cancelled=False, borrowed_parent_job_id=borrowed_parent_job_id,
            )
            entry.pop("budget_retry", None)
            self._budget_wake.set()
            return entry, done


    def _register_attempt(self, entry, attempt, binding) -> None:
        with self._lock:
            entry.update(
                attempt_id=attempt.attempt_id, attempt_generation=attempt.generation,
                driver=binding.driver,
            )
            self._budget_wake.set()

    def _retire_claim(self, job_id: str, done: shared.threading.Event) -> None:
        with self._lock:
            if self._done_events.get(job_id) is done:
                self._jobs.pop(job_id, None)
                self._done_events.pop(job_id, None)
        done.set()
        self._notify_job_waiters(job_id)
