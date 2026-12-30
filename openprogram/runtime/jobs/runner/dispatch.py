"""JobRunner dispatch operations."""
from __future__ import annotations
from concurrent.futures import Future
from openprogram.host._platform import background_passes
from openprogram.runtime.execution.attempts import BranchBusy
from openprogram.runtime.jobs.runner import shared


class DispatchOperations:
    def _activate_canonical_execution(self, execution_id: str, cancel_ev):
        """Lease and activate the canonical attempt for one Job execution."""
        from openprogram.runtime.execution import ActivationInput

        execution = self._execution_store.get_execution(execution_id)
        if execution is None or execution.status.value != "queued":
            return None
        binding = None
        abort_unbound = False
        try:
            leased, reserved = self._execution_attempts.lease(
                execution_id,
                expected_version=execution.status_version,
                owner_id=self._instance_id,
            )
            active, running = self._execution_attempts.activate(
                leased.attempt_id,
                generation=leased.generation,
                expected_execution_version=reserved.status_version,
            )
            driver = self._agent_driver()
            binding = self._run_control(
                driver.activate(active, ActivationInput(checkpoint=None)),
            )
            abort_unbound = True
            projected = shared._store_update_status(
                execution.session_id,
                execution_id,
                shared.JobStatus.RUNNING,
                started_at=active.activated_at,
            )
            if projected is None:
                raise RuntimeError(
                    f"job projection {execution_id!r} is unavailable after activation"
            )
            shared._broadcast_job_status(projected)
            # _bind_driver aborts its own failed bind. Only failures before
            # this call need the explicit pre-bind cleanup below.
            abort_unbound = False
            self._execution_control._bind_driver(binding)
            return active, running, binding
        except BranchBusy:
            raise
        except Exception:
            if abort_unbound and binding is not None:
                aborted = getattr(binding.driver, "activation_aborted", None)
                if callable(aborted):
                    try:
                        aborted(binding)
                    except Exception:
                        shared._log.exception(
                            "failed to abort unbound canonical job driver %s",
                            execution_id,
                        )
            # Canonical recovery is the only cleanup for an activated attempt;
            # it fences any partial owner before the resource claim is released.
            current = self._execution_store.get_execution(execution_id)
            if current is not None and current.current_attempt_id is not None:
                try:
                    self._execution_control.recover_owner_loss(
                        execution_id,
                        attempt_id=current.current_attempt_id,
                        generation=current.owner_lease.get("generation"),
                        # A Job resuming from its checkpoint stays paused there.
                        continuable=True,
                    )
                except Exception:
                    shared._log.exception(
                        "failed to recover canonical job activation %s", execution_id,
                    )
            return None


    def _activate_canonical_claim(self, claim, cancel_ev):
        """Lease and activate the canonical attempt for one resource claim."""
        return self._activate_canonical_execution(claim.job_id, cancel_ev)


    def _agent_driver(self):
        """Build the one Agent owner used by canonical Job activations."""
        from openprogram.runtime.conversation_link import agent_driver

        if self._agent_driver_factory is not None:
            return self._agent_driver_factory(
                self._execution_store, self._execution_control,
            )
        return agent_driver(
            self._execution_store,
            control_service=self._execution_control,
            event_sink=shared._broadcast,
            job_resume_resolver=self._governor.continuation_parent_msg_id,
        )


    def _activate_claimed_job_command(self, claim, command_id: str, cancel_ev):
        """Consume one resource-claimed Job command through RuntimeControlService."""
        command = self._execution_store.get_command(command_id)
        if command is None:
            return None
        try:
            driver = self._agent_driver()
            bindings = []

            async def activate(attempt, activation):
                binding = await driver.activate(attempt, activation)
                bindings.append(binding)
                return binding

            dispatch = self._run_control(
                self._execution_control.activate_accepted_job_command(
                    command_id=command_id,
                    execution_id=claim.job_id,
                    owner_id=self._instance_id,
                    activator=activate,
                ),
            )
            if not dispatch.delivered or len(bindings) != 1:
                return None
            binding = bindings[0]
            attempt = self._execution_attempts.get(binding.attempt_id)
            if attempt is None:
                return None
            return attempt, dispatch.execution, binding
        except BranchBusy:
            raise
        except Exception:
            shared._log.exception(
                "failed to activate claimed Job command %s for %s",
                command_id, claim.job_id,
            )
            return None


    def _claimed_resume_command_id(self, job_id: str) -> str | None:
        row = self._governor.ledger.run_tables().handle.first("job_admissions", job_id=job_id, state="live")
        value = row["resume_command_id"] if row is not None else None
        return value if isinstance(value, str) and value else None


    def _dispatch_loop(self) -> None:
        """Submit only durably claimed jobs to the executor."""
        while not self._shutdown_event.is_set():
            # Woken by every change that can let a claim succeed: a run-table
            # commit by another thread (an admission, a finished job, a
            # resource intent) or a self-update file (the maintenance
            # marker). The long wait is only a safety net.
            background_passes.wait(self._dispatch_wake, shared._DISPATCH_RESYNC_SECS)
            self._dispatch_wake.clear()
            # A continue/step command writes its intent before capacity is
            # claimed.  Reconcile that hand-off before selecting the next
            # admission so an available slot starts promptly without a
            # separate polling delay.
            try:
                self._resource_saga.reconcile()
            except Exception:
                shared._log.exception("failed to reconcile pending Job resource claims")
            blocked_sessions: set[str] = set()
            while not self._shutdown_event.is_set():
                try:
                    with self._initial_step_claim_lock:
                        claim = self._claim_job(blocked_sessions, self._claim_only_job_id)
                except Exception:
                    shared._log.exception("failed to claim next durable job")
                    break
                if claim is None:
                    break
                self._dispatch_claim(claim, blocked_sessions)


    def _claim_job(self, blocked_sessions: set[str], only_job_id: str | None):
        """Take one local slot and one durable claim, or neither."""
        from openprogram.runtime import maintenance

        if not self._executor_slots.acquire(blocking=False):
            return None
        claim = None
        try:
            claim = maintenance.claim_job(
                self._governor, state=self._maintenance_state, owner_instance_id=self._instance_id,
                excluded_sessions=blocked_sessions, only_job_id=only_job_id,
            )
            return claim
        finally:
            if claim is None:
                self._executor_slots.release()


    def _dispatch_claim(self, claim, blocked_sessions: set[str]):
        """Only a submitted driver takes ownership of the executor slot."""
        done = None
        try:
            done = self._submit_claim(claim, blocked_sessions)
            return done
        finally:
            if done is None:
                self._executor_slots.release()


    def _submit_claim(self, claim, blocked_sessions: set[str]):
        # The durable canonical record is the dispatch gate.  A
        # resumed Job remains paused until its resource claim reaches
        # this dispatcher, where RuntimeControlService creates its
        # next attempt.  JobStore is never used to upgrade lifecycle.
        canonical = self._execution_store.get_execution(claim.job_id)
        canonical_job = self._canonical_job(claim.job_id)
        resume_command_id = self._claimed_resume_command_id(claim.job_id)
        resume_command = (
            self._execution_store.get_command(resume_command_id)
            if resume_command_id is not None else None
        )
        claimed_resume = (
            canonical is not None
            and canonical.status.value in {"paused", "queued"}
            and resume_command is not None
            and resume_command.status.value == "accepted"
            and resume_command.kind.value in {
                "execution.continue", "execution.step",
            }
            and (
                canonical.status.value == "paused"
                or (
                    canonical.status.value == "queued"
                    and resume_command.kind.value == "execution.step"
                )
            )
        )
        if (
            canonical is None
            or (canonical.status.value != "queued" and not claimed_resume)
            or canonical_job is None
        ):
            if canonical is not None and canonical.status.value in {
                "completed", "cancelled", "failed", "interrupted",
            }:
                projected_ok = False
                try:
                    self._project_canonical_terminal(
                        canonical,
                        admission_owner_instance_id=self._instance_id,
                        admission_lease_generation=claim.lease_generation,
                    )
                    projected_ok = True
                except Exception:
                    shared._log.exception(
                        "failed to project terminal claim for %s",
                        claim.job_id,
                    )
                    # Keep the durable admission fenced while the
                    # projection is repaired, then return the slot.
                    try:
                        self._governor.block_dispatch(claim.job_id)
                        self._governor.requeue_job(
                            claim.job_id,
                            owner_instance_id=self._instance_id,
                            lease_generation=claim.lease_generation,
                        )
                    except Exception:
                        shared._log.exception(
                            "failed to park terminal claim for %s",
                            claim.job_id,
                        )
                if projected_ok:
                    self.retire_external_waiter(claim.job_id)
                self._dispatch_wake.set()
                return None
            reason_code = (
                canonical.reason_code
                if canonical is not None and canonical.reason_code
                else "error.canonical_admission"
            )
            projection = shared._store_load(claim.session_id, claim.job_id)
            if projection is not None and not shared.is_terminal(projection.status):
                try:
                    shared._store_update_status(
                        claim.session_id,
                        claim.job_id,
                        shared.JobStatus.ERRORED,
                        error="canonical execution admission is missing",
                        reason_code=reason_code,
                    )
                except Exception:
                    shared._log.exception(
                        "failed to terminalize invalid claim projection for %s",
                        claim.job_id,
                    )
            try:
                released = self._governor.release_job(
                    claim.job_id,
                    reason_code,
                    owner_instance_id=self._instance_id,
                    lease_generation=claim.lease_generation,
                )
            except Exception:
                released = False
                shared._log.exception(
                    "failed to release terminal claim for job %s",
                    claim.job_id,
                )
            if released:
                projection = shared._store_load(claim.session_id, claim.job_id)
                if projection is not None:
                    self._broadcast_job_status(projection)
                    self._update_attach_card(projection)
                with self._lock:
                    self._jobs.pop(claim.job_id, None)
                    done = self._done_events.pop(claim.job_id, None)
                if done is not None:
                    done.set()
                self._notify_job_waiters(claim.job_id)
                self._dispatch_wake.set()
            return None
        claimed_monotonic = self._monotonic()
        try:
            time_limits = self._claim_time_limits(
                claim.job_id, claim.lease_generation, claimed_monotonic,
            )
        except Exception:
            # A failed check or cancellation cannot authorize execution.
            # Leave the claimed work recoverable and continue other sessions.
            shared._log.exception("failed to prepare Job budget for %s", claim.job_id)
            blocked_sessions.add(claim.session_id)
            try:
                self._governor.requeue_job(
                    claim.job_id, owner_instance_id=self._instance_id,
                    lease_generation=claim.lease_generation,
                )
            except Exception:
                shared._log.exception("failed to return Job claim %s", claim.job_id)
            return None
        if time_limits is None:
            self._governor.release_job(
                claim.job_id, "budget.runtime_exhausted", owner_instance_id=self._instance_id,
                lease_generation=claim.lease_generation,
            )
            self._dispatch_wake.set()
            return None
        entry, done_ev = self._register_claim(
            claim.job_id, claim.session_id, claim.lease_generation, claimed_monotonic, time_limits,
        )
        cancel_ev, ctx = entry["event"], entry["context"]
        try:
            canonical_claim = (
                self._activate_claimed_job_command(
                    claim, resume_command_id, cancel_ev,
                )
                if claimed_resume and resume_command_id is not None
                else self._activate_canonical_claim(claim, cancel_ev)
            )
        except BranchBusy as busy:
            # Another turn took the branch since the claim: the Job goes back
            # to the queue, and who waits for it goes on waiting.
            shared._log.info("%s; the Job waits", busy)
            with self._lock:
                entry.pop("started_monotonic", None)
                entry["lease_generation"] = None
            self._governor.requeue_job(
                claim.job_id, owner_instance_id=self._instance_id,
                lease_generation=claim.lease_generation,
            )
            return None
        if canonical_claim is None:
            from openprogram.runtime.execution import ExecutionStatus

            with self._lock:
                entry.pop("started_monotonic", None)

            current_execution = self._execution_store.get_execution(claim.job_id)
            if claimed_resume:
                current_command = (
                    self._execution_store.get_command(resume_command_id)
                    if resume_command_id is not None else None
                )
                # An activation fault before RuntimeControlService
                # claims the command leaves the canonical execution
                # paused and the command accepted.  Return only this
                # fenced resource claim to the queue; it is not a
                # failed execution and must not be terminalized.
                if (
                    current_execution is not None
                    and current_execution.status.value == "paused"
                    and current_command is not None
                    and current_command.status.value == "accepted"
                ):
                    try:
                        self._governor.requeue_job(
                            claim.job_id,
                            owner_instance_id=self._instance_id,
                            lease_generation=claim.lease_generation,
                        )
                    except Exception:
                        shared._log.exception(
                            "failed to requeue paused Job resume %s",
                            claim.job_id,
                        )
                else:
                    try:
                        self._governor.release_job(
                            claim.job_id,
                            "resume.command_rejected",
                            owner_instance_id=self._instance_id,
                            lease_generation=claim.lease_generation,
                        )
                    except Exception:
                        shared._log.exception(
                            "failed to release rejected Job resume %s",
                            claim.job_id,
                        )
                with self._lock:
                    self._jobs.pop(claim.job_id, None)
                    done = self._done_events.pop(claim.job_id, None)
                if done is not None:
                    done.set()
                self._notify_job_waiters(claim.job_id)
                blocked_sessions.add(claim.session_id)
                return None
            if (
                current_execution is not None
                and current_execution.status.value == "queued"
            ):
                try:
                    current_execution = self._execution_store.transition_execution(
                        claim.job_id,
                        expected_version=current_execution.status_version,
                        target=ExecutionStatus.FAILED,
                        reason_code="error.activation_failed",
                    )
                except Exception:
                    current_execution = self._execution_store.get_execution(
                        claim.job_id,
                    )
            activation_reason = (
                current_execution.reason_code
                if current_execution is not None
                and current_execution.reason_code
                else "error.worker_lost"
            )
            self._governor.release_job(
                claim.job_id,
                activation_reason,
                owner_instance_id=self._instance_id,
                lease_generation=claim.lease_generation,
            )
            if current_execution is not None:
                self._project_canonical_terminal(current_execution)
            self._retire_claim(claim.job_id, done_ev)
            self._dispatch_wake.set()
            return None
        canonical_attempt, canonical_running, canonical_binding = canonical_claim
        self._register_attempt(entry, canonical_attempt, canonical_binding)
        with self._lock:
            entry["execution_version"] = canonical_running.status_version
        self._consume_pending_canonical_cancel(
            claim.job_id,
            canonical_attempt.attempt_id,
            canonical_attempt.generation,
            cancel_ev,
        )
        try:
            future: Future = self._pool.submit(
                ctx.run, self._run_one, claim.job_id, claim.session_id,
                cancel_ev, done_ev, claim.lease_generation,
                canonical_attempt.attempt_id, canonical_attempt.generation,
                canonical_binding,
            )
        except Exception:
            from openprogram.runtime.conversation_link import unregister_cancel_event
            unregister_cancel_event(
                claim.session_id, cancel_ev, execution_id=claim.job_id,
            )
            updated = None
            try:
                updated = self._finalize_job_status(
                    claim.session_id,
                    claim.job_id,
                    claim.lease_generation,
                    shared.JobStatus.ERRORED,
                    "error.dispatch_failed",
                    attempt_id=canonical_attempt.attempt_id,
                    attempt_generation=canonical_attempt.generation,
                    error="executor submission failed",
                )
            except Exception:
                shared._log.exception(
                    "failed to durably finalize undispatched job %s",
                    claim.job_id,
                )
            if updated is None:
                current = shared._store_load(claim.session_id, claim.job_id)
                if current is not None and shared.is_terminal(current.status):
                    updated = current
            if updated is not None:
                self._broadcast_job_status(updated)
                self._update_attach_card(
                    updated, error_text="executor submission failed",
                )
                self._retire_claim(claim.job_id, done_ev)
            self._dispatch_wake.set()
            shared._log.exception("failed to submit claimed job %s", claim.job_id)
            return None
        with self._lock:
            if self._jobs.get(claim.job_id) is entry:
                entry["future"] = future
        return done_ev


    def _run_one(
        self, job_id: str, claimed_session_id: str,
        cancel_ev: shared.threading.Event, done_ev: shared.threading.Event,
        lease_generation: int, attempt_id: str | None = None,
        attempt_generation: int | None = None,
        binding=None,
    ) -> None:
        """Worker thread entry point.

        Wraps :func:`run_agent_turn` so the same code that handles the
        synchronous ``/spawn`` path runs underneath us. Catches
        everything so a buggy tool doesn't leave the job pinned at
        ``running`` forever — exceptions flip to ``errored``.

        Important: the dispatcher's cancel hook reads
        ``run_control._current_session_id`` from the worker thread
        ContextVar. We bind it at entry so the hook can find the
        right session.
        """
        # The canonical AgentProductionDriver owns the only provider turn.
        # JobRunner retains resource fencing and the Job projection, but
        # never starts a second inner execution for this Job identity.
        self._wait_for_canonical_driver(
            job_id,
            claimed_session_id,
            done_ev,
            lease_generation,
            attempt_id,
            attempt_generation,
            binding,
        )


    def _wait_for_canonical_driver(
        self,
        job_id: str,
        session_id: str,
        done_ev: shared.threading.Event,
        lease_generation: int,
        attempt_id: str | None,
        attempt_generation: int | None,
        binding,
    ) -> None:
        """Wait for the canonical Agent owner and project only its outcome."""
        result = None
        try:
            if attempt_id is None or attempt_generation is None:
                raise RuntimeError("canonical attempt identity is unavailable")
            if binding is None:
                raise RuntimeError("canonical driver binding is unavailable")
            result = binding.handle.done.result()
        except Exception:
            shared._log.exception("canonical Agent owner ended unexpectedly for %s", job_id)
        finally:
            execution = self._execution_store.get_execution(job_id)
            try:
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
                            head_id=shared._turn_head_id(self._execution_store, job_id, result),
                            result_text=getattr(result, "final_text", None),
                            error=getattr(result, "error", None),
                        ),
                        admission_owner_instance_id=self._instance_id,
                        admission_lease_generation=lease_generation,
                    )
                    self._execution_control.reconcile_terminal_cancel(execution)
                    projected = shared._store_load(session_id, job_id)
                    if projected is not None and shared.is_terminal(projected.status):
                        self._broadcast_job_status(projected)
                        self._update_attach_card(
                            projected,
                            error_text=projected.error,
                        )
                elif execution is not None and execution.status.value == "paused":
                    self.release_paused_job_resource(
                        job_id, reason_code="pause.safe_point",
                        attempt_id=attempt_id, generation=attempt_generation,
                        resource_lease_generation=lease_generation,
                    )
            except Exception:
                shared._log.exception("failed to project canonical Job completion for %s", job_id)
            self._retire_claim(job_id, done_ev)
            self._executor_slots.release()
            self._dispatch_wake.set()

