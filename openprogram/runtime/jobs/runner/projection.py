"""JobRunner projection operations."""
from __future__ import annotations
import time
from openprogram.runtime.execution.model import RESTART_NOT_CONTINUED, UNFINISHED_BEFORE_SESSION_LOGS
from openprogram.runtime.jobs.runner import shared

_ENDED_BY_RESTART = "Stopped after a restart: the run that started this agent has ended."
# A Job that had ended and was closed here is closed again this often: its
# release is a durable intent the resource pass replays on its own, and an
# empty worktree is removed on the first close.
RECLOSE_SECONDS = 300.0
_clock = time.monotonic


def _written_reply(execution_store, execution) -> str | None:
    """The reply row admission named for the Job, once its turn wrote it;
    a turn stopped before writing anything has no branch tip."""
    head_id = shared._turn_head_id(execution_store, execution.execution_id, None)
    if not head_id:
        return None
    try:
        from openprogram.runtime.context.session_database import default_db
        return head_id if default_db().message_exists(execution.session_id, head_id) else None
    except Exception:
        shared._log.debug("reply row of %s not checked", execution.execution_id, exc_info=True)
        return None


class ProjectionOperations:
    def _project_canonical_terminal(
        self, execution, *, terminal_fields: dict[str, shared.Any] | None = None,
        admission_owner_instance_id: str | None = None,
        admission_lease_generation: int | None = None,
    ) -> None:
        from openprogram.runtime.execution import ExecutionStatus

        status_map = {
            ExecutionStatus.COMPLETED: shared.JobStatus.COMPLETED,
            ExecutionStatus.CANCELLED: shared.JobStatus.CANCELLED,
            ExecutionStatus.FAILED: shared.JobStatus.ERRORED,
            ExecutionStatus.INTERRUPTED: shared.JobStatus.ERRORED,
        }
        status = status_map.get(execution.status)
        if status is None:
            return
        # Startup recovery also visits foreground Agent executions. Their
        # validated immutable input distinguishes them from resource-admitted
        # Jobs; a missing or corrupt Job input must still fail closed below.
        if self._execution_store.get_agent_turn_input(execution.execution_id) is not None:
            return
        # A durable finalization intent is the sole source of terminal
        # projection fields.  In particular, recovery must not replace a
        # pending result/error/head with fields reconstructed from the
        # canonical execution row.
        pending_lookup = getattr(self._governor, "pending_finalization", None)
        pending = pending_lookup(execution.execution_id) if pending_lookup else None
        if pending is not None:
            self._project_pending_canonical_terminal(pending)
            return
        job = shared._store_load(execution.session_id, execution.execution_id)
        if (
            job is not None
            and not shared.is_terminal(job.status)
            and terminal_fields is None
            and status is shared.JobStatus.COMPLETED
            and self._local_owner_will_project_completed(execution.execution_id)
        ):
            # Dispatcher inserts _jobs/_done_events before the pool future
            # exists and before _wait_for_canonical_driver stamps result_text.
            # Reconstructing COMPLETED here would freeze an empty absorbing row.
            return
        if job is not None and not shared.is_terminal(job.status):
            # Without a turn result (a stop, a restart) the Job's branch
            # tip is still the reply row admission named for it: a stopped
            # helper's partial work is on that row, and its caller is told
            # where to read it.
            projection_fields = terminal_fields or shared._terminal_fields(
                status, execution.reason_code or status.value,
                head_id=_written_reply(self._execution_store, execution),
                error=_ENDED_BY_RESTART if execution.reason_code == RESTART_NOT_CONTINUED else None,
            )
            try:
                shared._store_write_terminal(
                    execution.session_id,
                    execution.execution_id,
                    projection_fields,
                )
            except ValueError:
                pass
            except Exception:
                enqueue = getattr(
                    self._governor, "enqueue_terminal_projection", None,
                )
                persisted = False
                if enqueue is not None:
                    try:
                        persisted = bool(enqueue(
                            execution.execution_id, projection_fields,
                        ))
                    except Exception:
                        shared._log.exception(
                            "failed to persist terminal projection intent for %s",
                            execution.execution_id,
                        )
                if not persisted:
                    block_dispatch = getattr(self._governor, "block_dispatch", None)
                    if block_dispatch is not None:
                        block_dispatch(
                            execution.execution_id,
                            phase="projection",
                        )
                    raise RuntimeError(
                        "terminal projection recovery required",
                    )
                # The ledger intent is durable; the next reconciliation pass
                # retries the JobStore write before releasing admission.
                self._dispatch_wake.set()
                return
        if execution.reason_code == UNFINISHED_BEFORE_SESSION_LOGS:
            # The migration closed this run from an older profile. It holds no
            # admission here and has no Job input to find one from.
            return
        canonical_job = self._canonical_job(execution.execution_id)
        if canonical_job is None or not canonical_job.admission_id:
            if (job is not None and shared.is_terminal(job.status)
                    and self._governor.admission_fence(execution.execution_id) is None):
                # An old Job that had ended, its input and admission both gone, holds nothing to release.
                return
            raise RuntimeError("terminal Job projection has no immutable admission")
        if admission_owner_instance_id is None or admission_lease_generation is None:
            admission_fence = self._governor.admission_fence(
                execution.execution_id,
            )
            if admission_fence is not None:
                admission_owner_instance_id, admission_lease_generation = (
                    admission_fence
                )
        self._resource_saga.request_release(
            execution.execution_id,
            admission_id=canonical_job.admission_id,
            reason_code=execution.reason_code or status.value,
            attempt_id=execution.current_attempt_id,
            generation=execution.owner_lease.get("generation"),
            resource_lease_generation=admission_lease_generation,
            terminal_version=execution.status_version,
        )
        self._resource_saga.reconcile()
        if status is shared.JobStatus.CANCELLED and canonical_job.worktree_id:
            from openprogram.state.worktree.manager import get_manager
            from openprogram.state.worktree.types import WorktreeStatus

            manager = get_manager()
            worktree = manager.get_worktree(canonical_job.worktree_id)
            if worktree is not None and worktree.status not in {
                WorktreeStatus.DISCARDED,
                WorktreeStatus.KEPT,
                WorktreeStatus.MERGED,
            }:
                # The Job has ended: this is its end.
                manager.discard_worktree(canonical_job.worktree_id, force=True, owner_done=True)
        elif canonical_job.worktree_id:
            # A sub-agent's own worktree that ended with nothing in it
            # goes away; one with changes waits for merge or discard.
            try:
                from openprogram.state.worktree.manager import get_manager
                get_manager().discard_if_unchanged(canonical_job.worktree_id)
            except Exception:
                shared._log.debug("worktree cleanup skipped", exc_info=True)
        clear_resume = getattr(self._governor, "clear_resume_parent_msg_id", None)
        if clear_resume is not None:
            clear_resume(execution.execution_id)
        if not self._local_owner_will_project_completed(execution.execution_id):
            self._notify_job_waiters(execution.execution_id)


    def _prepare_canonical_terminal(
        self, execution, command_id: str | None = None,
    ) -> bool:
        """Block queued admission before canonical cancellation can terminalize."""
        block_dispatch = getattr(self._governor, "block_dispatch", None)
        if block_dispatch is None:
            return False
        return bool(block_dispatch(
            execution.execution_id,
            command_id=command_id,
            phase="prepared",
        ))


    def _recover_canonical_terminal_prepare(
        self, execution, command_id: str,
    ) -> bool:
        mark_recovery = getattr(
            self._governor, "mark_terminal_dispatch_recovery", None,
        )
        if mark_recovery is None:
            return False
        return bool(mark_recovery(execution.execution_id, command_id=command_id))


    def _project_pending_canonical_terminal(self, intent) -> bool:
        """Replay one durable terminal intent and then release its exact fence."""
        (
            job_id, session_id, owner_instance_id,
            lease_generation, fields_json, _state,
        ) = intent
        try:
            fields = self._governor._terminal_fields(fields_json)
        except ValueError:
            shared._log.error("invalid terminal projection intent for %s", intent)
            return False
        job = shared._store_load(session_id, job_id)
        if job is None:
            return False
        if not shared.is_terminal(job.status):
            try:
                shared._store_write_terminal(session_id, job_id, fields)
            except ValueError:
                pass
            except Exception:
                return False
            job = shared._store_load(session_id, job_id)
        if job is None or not shared.is_terminal(job.status):
            return False
        actual_fields = {
            "status": job.status.value,
            "head_id": job.head_id,
            "result_text": job.result_text,
            "error": job.error,
            "reason_code": job.reason_code,
        }
        if actual_fields != fields:
            return False
        complete = getattr(self._governor, "complete_pending_finalization", None)
        if complete is None or not complete(
            job_id,
            owner_instance_id=owner_instance_id,
            lease_generation=lease_generation,
            fields_json=fields_json,
            reason_code=fields["reason_code"],
        ):
            return False
        clear_resume = getattr(self._governor, "clear_resume_parent_msg_id", None)
        if clear_resume is not None:
            clear_resume(job_id)
        return True


    def _local_owner_will_project_completed(self, job_id: str) -> bool:
        """True while this runner still owns the worker that stamps result_text.

        The dispatcher writes ``_jobs`` and ``_done_events`` before activating
        the canonical driver and before ``_pool.submit(_run_one)``, so ``future``
        may still be None when the driver is already terminal.
        ``_wait_for_canonical_driver`` pops both maps only after it attempts
        the field-bearing projection.
        """
        with self._lock:
            entry = self._jobs.get(job_id)
            if entry is None or job_id not in self._done_events:
                return False
            future = entry.get("future")
            return future is None or not future.done()


    def _closed_already(self, job, execution) -> bool:
        """Whether an earlier pass, or an earlier Worker, left nothing to do for this ended Job.

        Its admission is released and so is the claim this very ending asked
        to release. A Job with a worktree of its own is not judged here: the
        folder is outside these records.
        """
        closed = getattr(self._governor, "admission_closed", None)
        if closed is None or job.worktree_id or not closed(job.id):
            return False
        released = self._execution_store.list_resource_intents(execution_id=job.id)
        return (all(intent["state"] == "applied" for intent in released)
                and any(intent["kind"] == "resource.release.intent"
                        and intent["payload"].get("terminal_version") == execution.status_version
                        for intent in released))


    def _open_jobs(self) -> list[shared.Job]:
        """The Jobs whose admission is not released: all that a claim depends on."""
        loaded = (shared._store_load(*key) for key in self._governor.open_admissions())
        return [job for job in loaded if job is not None]


    def _jobs_of_a_pass(self) -> list[shared.Job]:
        """The Jobs of the conversations where one is not over, those that still hold an admission, and ended ones
        whose execution changed since the last pass.

        Passes follow every change of a run, and most Jobs a profile ever ran
        are over: all of them are read again every :data:`RECLOSE_SECONDS`.
        """
        tables = self._execution_store.tables
        seen, self._executions_seen = getattr(self, "_executions_seen", 0), tables.changes["executions"]
        changed = tables.changed_since("executions", seen)
        now, walked = _clock(), getattr(self, "_walked_at", None)
        if changed is None or walked is None or now - walked >= RECLOSE_SECONDS:
            self._walked_at = now
            return self.list_jobs()
        from openprogram.state.store import default_store

        jobs = [job for session_id in default_store().catalog.with_document("jobs.json", open=True)
                for job in shared._store_list(session_id)]
        there = {job.id for job in jobs}
        again = (execution for job_id, in changed if job_id in self._closed_terminals
                 and (execution := self._execution_store.get_execution(job_id)) is not None)
        ended = (shared._store_load(execution.session_id, execution.execution_id) for execution in again)
        return jobs + [job for job in (*self._open_jobs(), *ended) if job is not None and job.id not in there]


    def _project_existing_canonical_terminals(self, *, open_only: bool = False) -> list[tuple[str, str]]:
        """Close projection gaps left by a crash or by an ending made straight in the store.

        ``open_only`` visits the Jobs with an open admission only. Returns each Job this pass ended, for its
        card and status to follow.
        """
        completed: list[tuple[str, str]] = []
        pending_ids: set[str] = set()
        pending_list = getattr(self._governor, "pending_finalizations", None)
        if pending_list is not None:
            for intent in pending_list():
                job_id = str(intent[0])
                pending_ids.add(job_id)
                if self._project_pending_canonical_terminal(intent):
                    completed.append((job_id, str(intent[1])))
        jobs = self._open_jobs() if open_only else self._jobs_of_a_pass()
        # The notice pass that follows reads again only the conversations
        # this listing shows it could have work in.
        self._pass_jobs = jobs
        for job in jobs:
            if job.id in pending_ids:
                continue
            execution = self._execution_store.get_execution(job.id)
            if execution is not None and execution.status.value in {
                "completed", "cancelled", "failed", "interrupted",
            }:
                try:
                    self._execution_control.reconcile_terminal_cancel(execution)
                except Exception:
                    shared._log.exception(
                        "failed to reconcile terminal cancel command for %s",
                        execution.execution_id,
                    )
                # Every Job a profile ever ran is listed on every pass; one
                # already closed in this state has nothing new to close.
                closed = getattr(self, "_closed_terminals", None)
                if closed is None:
                    closed = {}
                    self._closed_terminals = closed
                was_ended = shared.is_terminal(job.status)
                state, now = (execution.status_version, job.status), _clock()
                known = closed.get(job.id)
                if (was_ended and known is not None and known[0] == state
                        and now - known[1] < RECLOSE_SECONDS):
                    continue
                if was_ended and self._closed_already(job, execution):
                    closed[job.id] = (state, now)
                    continue
                fence = getattr(self._governor, "admission_fence", None)
                try:
                    owner_generation = fence(job.id) if fence is not None else None
                    self._project_canonical_terminal(
                        execution,
                        admission_owner_instance_id=(
                            owner_generation[0] if owner_generation is not None else None
                        ),
                        admission_lease_generation=(
                            owner_generation[1] if owner_generation is not None else None
                        ),
                    )
                except Exception:
                    # One Job that cannot be closed does not keep the others open.
                    if known is None or known[0] != state or now - known[1] >= RECLOSE_SECONDS:
                        shared._log.exception("the ended Job %s was not closed", job.id)
                        closed[job.id] = (state, now)
                    continue
                if was_ended:
                    closed[job.id] = (state, now)
                else:
                    projected = shared._store_load(execution.session_id, job.id)
                    if projected is not None and shared.is_terminal(projected.status):
                        completed.append((job.id, execution.session_id))
        return completed


    def _reconcile_terminal_dispatch_barriers(self) -> None:
        """Reconcile pre-cancel fences with the canonical execution owner."""
        unblock = getattr(self._governor, "unblock_terminal_dispatch", None)
        if unblock is None:
            return
        admission_state = getattr(self._governor, "admission_state", None)
        restore = getattr(
            self._governor, "restore_terminal_dispatch_claim", None,
        )
        for execution in self._execution_store.list_nonterminal():
            if admission_state is None:
                if (
                    execution.status.value == "queued"
                    and execution.current_attempt_id is None
                ):
                    try:
                        unblock(execution.execution_id)
                    except Exception:
                        shared._log.exception(
                            "failed to reconcile terminal dispatch barrier for %s",
                            execution.execution_id,
                        )
                continue
            try:
                admission = admission_state(execution.execution_id)
                if admission is None or not admission[3]:
                    continue
                state, owner, lease_generation, _blocked, *_barrier = admission
                if (
                    execution.status.value == "queued"
                    and execution.current_attempt_id is None
                ):
                    unblock(
                        execution.execution_id,
                        expected_state=state,
                        expected_owner_instance_id=owner,
                        expected_lease_generation=lease_generation,
                    )
                    continue
                if restore is None:
                    continue
                canonical_owner = execution.owner_lease.get("owner_id")
                canonical_generation = execution.owner_lease.get("generation")
                if (
                    execution.current_attempt_id is not None
                    and isinstance(canonical_owner, str)
                    and isinstance(canonical_generation, int)
                ):
                    restore(
                        execution.execution_id,
                        expected_state=state,
                        expected_owner_instance_id=owner,
                        expected_lease_generation=lease_generation,
                        target_state=(
                            "stopping"
                            if execution.status.value == "cancelling"
                            else "live"
                        ),
                        owner_instance_id=canonical_owner,
                        lease_generation=canonical_generation,
                        reason_code=execution.reason_code,
                    )
                elif execution.status.value in {
                    "paused", "cancelling", "reconciliation_required",
                }:
                    restore(
                        execution.execution_id,
                        expected_state=state,
                        expected_owner_instance_id=owner,
                        expected_lease_generation=lease_generation,
                        target_state="released",
                        reason_code=execution.reason_code,
                    )
            except Exception:
                shared._log.exception(
                    "failed to reconcile terminal dispatch barrier for %s",
                    execution.execution_id,
                )

