"""JobRunner service operations."""
from __future__ import annotations
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, suppress
import os
import time
import uuid
from typing import Iterable
from openprogram.runtime.jobs.runner import shared
from openprogram.runtime.jobs.runner.admission import AdmissionOperations
from openprogram.runtime.jobs.runner.projection import ProjectionOperations
from openprogram.runtime.jobs.runner.borrowed import BorrowedOperations
from openprogram.runtime.jobs.runner.cancellation import CancellationOperations
from openprogram.runtime.jobs.runner.dispatch import DispatchOperations
from openprogram.runtime.jobs.runner.recovery import RecoveryOperations
from openprogram.runtime.jobs.runner.progress import ProgressOperations



class _Shutdown(shared.threading.Event):
    """The runner's shutdown, which also wakes every loop's own event."""

    def __init__(self, *wakes: shared.threading.Event) -> None:
        super().__init__()
        self._wakes = wakes

    def set(self) -> None:
        super().set()
        for wake in self._wakes:
            wake.set()

def _record_files_of(session_ids: tuple[str, ...]) -> None:
    """Record what the turns that ran when the Worker ended had changed in their projects."""
    from openprogram.runtime import conversation_link

    for session_id in session_ids:
        conversation_link.record_files_left(session_id)


def _check_execution_control_signal(execution_id: str | None) -> str | None:
    """Inspect canonical ExecutionStore for pending cancel, steer, or pause on ``execution_id``."""
    if not execution_id:
        return None
    try:
        from openprogram.runtime.execution import default_store
        from openprogram.runtime.execution.model import (
            CommandKind,
            CommandStatus,
            ExecutionStatus,
        )

        store = default_store()
        execution = store.get_execution(execution_id)
        if execution is not None and execution.status in {
            ExecutionStatus.CANCELLING,
            ExecutionStatus.CANCELLED,
            ExecutionStatus.FAILED,
            ExecutionStatus.INTERRUPTED,
        }:
            return "cancelled"
        commands = store.list_commands(
            execution_id,
            statuses=(CommandStatus.ACCEPTED, CommandStatus.APPLYING),
        )
        for cmd in commands:
            if cmd.kind is CommandKind.CANCEL:
                return "cancelled"
        for cmd in commands:
            if cmd.kind is CommandKind.STEER:
                return "steer"
        for cmd in commands:
            if cmd.kind is CommandKind.PAUSE:
                return "pause"
    except Exception:
        shared._log.debug(
            "execution control signal check failed for %s", execution_id, exc_info=True,
        )
    return None


def _is_cancel_triggered(cancel_event: shared.Any) -> bool:
    """True when either ``cancel_event`` or ambient run cancellation is triggered."""
    if cancel_event is not None and getattr(cancel_event, "is_set", None):
        try:
            if cancel_event.is_set():
                return True
        except Exception:
            shared._log.debug("cancel_event.is_set check failed", exc_info=True)
    try:
        from openprogram.host.cancellation import Cancelled, check_cancelled

        check_cancelled()
    except Cancelled:
        return True
    except BaseException:
        shared._log.debug("ambient cancellation check raised non-cancel error", exc_info=True)
    return False


def _snapshot_jobs_sync(
    runner: "JobRunner",
    job_ids: tuple[str, ...],
) -> tuple[list[shared.Job], list[tuple[shared.Job, shared.Any]], list[shared.Job], list[str]]:
    """Classify ``job_ids`` into ``(completed, stopped, running, unknown)``."""
    completed: list[shared.Job] = []
    stopped: list[tuple[shared.Job, shared.Any]] = []
    running: list[shared.Job] = []
    unknown: list[str] = []
    shutting_down = getattr(runner, "_shutdown_event", None)
    is_shutting_down = bool(shutting_down is not None and shutting_down.is_set())
    local_owner_check = getattr(runner, "_local_owner_will_project_completed", None)
    stopped_check = getattr(runner, "stopped_execution", None)
    for jid in job_ids:
        job = runner.get_job(jid)
        if job is None:
            unknown.append(jid)
            continue
        if shared.is_terminal(job.status):
            if (
                not is_shutting_down
                and callable(local_owner_check)
                and local_owner_check(jid)
            ):
                running.append(job)
            else:
                completed.append(job)
            continue
        stopped_exec = stopped_check(jid) if callable(stopped_check) else None
        if stopped_exec is not None:
            stopped.append((job, stopped_exec))
        else:
            running.append(job)
    return completed, stopped, running, unknown


def _bind_wait_subscriptions(
    runner: "JobRunner",
    job_ids: tuple[str, ...],
    on_signal: shared.Callable[[str], None],
    *,
    loop: shared.Any = None,
    cancel_event: shared.Any = None,
    steer_event: shared.Any = None,
    execution_id: str | None = None,
) -> list[shared.Callable[[], None]]:
    """Register all event-driven wake sources before state inspection."""
    from openprogram.host.cancellation import on_cancel as register_host_cancel
    from openprogram.runtime.execution.run_control import wakeups

    cleanups: list[shared.Callable[[], None]] = []
    sub = getattr(runner, "subscribe_job_events", None)
    if callable(sub):
        cleanups.append(sub(job_ids, lambda jid: on_signal(f"job:{jid}")))
    if cancel_event is not None:
        h_cancel = wakeups.register(cancel_event, lambda: on_signal("cancel"), loop=loop)
        cleanups.append(lambda h=h_cancel: wakeups.unregister(h))
    if steer_event is not None:
        h_steer = wakeups.register(steer_event, lambda: on_signal("steer"), loop=loop)
        cleanups.append(lambda h=h_steer: wakeups.unregister(h))
    if execution_id:
        h_exec = wakeups.register_execution(
            execution_id, lambda: on_signal("exec"), loop=loop,
        )
        cleanups.append(lambda h=h_exec: wakeups.unregister_execution(h))
    try:
        forget_cancel = register_host_cancel(lambda: on_signal("cancel"))
        cleanups.append(forget_cancel)
    except Exception:
        shared._log.debug("host cancellation listener unavailable", exc_info=True)
    return cleanups


def _run_cleanups(cleanups: list[shared.Callable[[], None]]) -> None:
    for cleanup in cleanups:
        try:
            cleanup()
        except Exception:
            shared._log.debug("wait cleanup callback failed", exc_info=True)


class JobRunner(AdmissionOperations, ProjectionOperations, BorrowedOperations, CancellationOperations, DispatchOperations, RecoveryOperations, ProgressOperations):
    """Singleton job pool. Use :func:`get_runner`.

    Public surface:

      * :meth:`spawn_job` — submit, return job_id
      * :meth:`cancel_execution` — set cancel event, schedule timeout,
        cascade to descendant jobs (parent_job_id chain)
      * :meth:`get_job` / :meth:`list_jobs` — read
      * :meth:`await_job` — block until terminal, return final Job

    The runner is *thread-safe* — all maps are guarded by
    ``self._lock``.
    """


    def __init__(
        self,
        max_workers: shared.Optional[int] = None,
        *,
        governor=None,
        monotonic_clock: shared.Callable[[], float] | None = None,
        budget_poll_seconds: float | None = None,
        agent_driver_factory: shared.Callable[[shared.Any, shared.Any], shared.Any] | None = None,
        stored_jobs_later: bool = False,
    ) -> None:
        """``stored_jobs_later`` reconciles only what a claim, a turn or an
        open card depends on before the dispatcher starts. Jobs that already
        ended, and records whose execution is gone, are the first thing the
        reconciler looks at.
        """
        self._stored_jobs_later = stored_jobs_later
        if max_workers is None:
            try:
                max_workers = int(
                    os.environ.get("OPENPROGRAM_JOB_WORKERS")
                    or shared._DEFAULT_MAX_WORKERS
                )
            except ValueError:
                max_workers = shared._DEFAULT_MAX_WORKERS
        if max_workers < 1:
            max_workers = 1
        self.max_workers = max_workers
        self._owns_governor = governor is None
        if governor is None:
            from openprogram.runtime.jobs.resource_governance import ResourceGovernor
            from openprogram.state.store import default_store
            from openprogram.models.usage.ledger import UsageLedger

            governor = ResourceGovernor(
                UsageLedger(default_store().root_path.parent / "usage.db")
            )
        self._governor = governor
        self._agent_driver_factory = agent_driver_factory
        self._monotonic = monotonic_clock or time.monotonic
        # The budget loop sleeps until the earliest deadline in this clock.
        # An injected clock (a test) is not real time, so the loop then
        # looks every ``budget_poll_seconds`` instead.
        self._budget_real_clock = monotonic_clock is None
        self._budget_poll_seconds = budget_poll_seconds
        # Canonical execution state is authoritative for public Jobs.  The
        # legacy JobStore remains a projection for existing surfaces.
        from openprogram.runtime.execution import (
            AttemptStore,
            DriverRegistry,
            RuntimeControlService,
        )
        from openprogram.runtime.execution.store import default_store as default_execution_store
        self._execution_store = default_execution_store()
        with shared._RUNNERS_BY_EXECUTION_LOCK:
            shared._RUNNERS_BY_EXECUTION_PATH[str(self._execution_store.path)] = self
        self._execution_attempts = AttemptStore(self._execution_store)
        self._execution_registry = DriverRegistry()
        self._execution_control = RuntimeControlService(
            self._execution_store,
            self._execution_attempts,
            self._execution_registry,
            owner_id=f"job-control-{os.getpid()}",
            cancel_grace_seconds=shared._CANCEL_ESCALATION_SECS,
        )
        self._instance_id = f"worker_{os.getpid()}_{uuid.uuid4().hex}"
        from openprogram.runtime.execution.recovery.resource_saga import ResourceSaga
        from openprogram.runtime.execution.waits import DurableWaitStore

        self._resource_saga = ResourceSaga(
            self._execution_store,
            self._governor,
            owner_id=self._instance_id,
        )
        self._execution_waits = DurableWaitStore(self._execution_store)
        self._wait_recovery_tasks: set[shared.asyncio.Task] = set()
        # Every canonical terminal transition, including a transport-neutral
        # cancel command, must converge the JobStore projection and release
        # its admission.  The observer is attached before startup recovery so
        # recovery-generated terminal states use the same path.
        self._execution_control.set_terminal_observer(
            self._project_canonical_terminal,
        )
        self._execution_control.set_pause_observer(
            self._release_paused_canonical_resource,
        )
        self._execution_control.set_terminal_preparer(
            self._prepare_canonical_terminal,
        )
        self._execution_control.set_terminal_recovery(
            self._recover_canonical_terminal_prepare,
        )
        self._execution_control.set_wait_suspension_observer(
            lambda suspension: self.release_paused_job_resource(
                suspension.execution.execution_id,
                reason_code="wait.safe_point",
            ),
        )
        self._execution_control.set_wait_resume_scheduler(
            self._queue_wait_resume,
        )
        # Maintenance is read from the same profile as the stores above, for
        # the runner's whole life: the dispatch loop must not follow a state
        # directory that changes after it started.
        from openprogram.runtime import maintenance
        self._maintenance_state = maintenance.open_state()
        self._claim_only_job_id: str | None = None
        self._pass_jobs: list | None = None
        self._closed_terminals: dict = {}
        self._claim_scope_lock = shared.threading.Lock()
        # Held by a queued Job's first step from its claim intent to its
        # claim, and by the dispatcher around each claim it makes.
        self._initial_step_claim_lock = shared.threading.Lock()
        self._dispatch_wake = shared.threading.Event()
        self._reconcile_wake = shared.threading.Event()
        self._budget_wake = shared.threading.Event()
        # The loops sleep on their own wake events: a shutdown wakes them.
        self._shutdown_event = _Shutdown(
            self._dispatch_wake, self._reconcile_wake, self._budget_wake,
        )
        # The repair passes below ask what runs here: nothing yet.
        self._lock = shared.threading.Lock()
        # job_id → {"event": Event, "future": Future, "session_id": str}
        self._jobs: dict[str, dict[str, shared.Any]] = {}
        # job_id → threading.Event used to wake await_job() callers.
        self._done_events: dict[str, shared.threading.Event] = {}
        # Event-driven job-terminal subscribers: token → (target_ids_or_None, callback).
        self._terminal_waiters: dict[
            int, tuple[frozenset[str] | None, shared.Callable[[str], None]]
        ] = {}
        self._terminal_waiter_seq = 0
        # delivery session id → lock serialising follow-up turns on that
        # session. Two sub-agents finishing at once each want to append at
        # HEAD; without this they read the same HEAD and write siblings.
        # See ``_dispatch_followup``.
        self._followup_locks: dict[str, shared.threading.Lock] = {}
        # Canonical recovery is authoritative and startup-fatal.  The
        # projection/legacy reconciliation below must not hide a canonical
        # recovery failure.
        from openprogram.runtime.execution import recover_execution_startup
        startup_recovery = recover_execution_startup(
            control_service=self._execution_control,
        )
        self._recovered_sessions = {
            recovery.execution.session_id for recovery in startup_recovery.canonical
        }
        if self._recovered_sessions:
            shared.threading.Thread(
                target=_record_files_of, args=(tuple(self._recovered_sessions),),
                name="op-files-after-restart", daemon=True,
            ).start()
        # Before the pool opens, a "running" Job of a previous process is
        # flipped to errored, and every admission the dispatcher below could
        # claim is settled.
        self._reconcile_legacy_jobs()
        self._reconcile_resources(open_only=stored_jobs_later)
        self._resource_saga.reconcile()
        self._migrate_orphan_job_projections(self._open_jobs() if stored_jobs_later else self.list_jobs())
        self._recover_orphan_canonical_jobs()
        for recovery in startup_recovery.canonical:
            if getattr(recovery.execution.status, "value", None) in {
                "completed", "cancelled", "failed", "interrupted",
            }:
                self._project_canonical_terminal(recovery.execution)
        self._pool = ThreadPoolExecutor(
            max_workers=max_workers,
            thread_name_prefix="op-job",
        )
        self._project_existing_canonical_terminals(open_only=stored_jobs_later)
        self._executor_slots = shared.threading.BoundedSemaphore(max_workers)
        self._dispatcher_thread = shared.threading.Thread(
            target=self._dispatch_loop,
            daemon=True,
            name="op-job-dispatcher",
        )
        self._dispatcher_thread.start()
        self._reconciler_thread = shared.threading.Thread(
            target=self._reconcile_loop,
            daemon=True,
            name="op-job-reconciler",
        )
        self._reconciler_thread.start()
        self._budget_thread = shared.threading.Thread(
            target=self._budget_loop,
            daemon=True,
            name="op-job-budget",
        )
        self._budget_thread.start()
        self._subscribe_to_changes()
        # A new runner may inherit dispatch-ready jobs from the durable
        # admission ledger.  Trigger the first scan once initialization is
        # complete.
        self._dispatch_wake.set()


    #: Run tables whose change can let a queued Job be claimed.
    _DISPATCH_TABLES = frozenset({
        "job_admissions", "job_finalizations", "execution_resource_intents",
        "executions",  # a turn that ends gives its branch up, as a released claim does (TURN_ENDED_TOPIC)
    })

    def _subscribe_to_changes(self) -> None:
        """Wake the dispatcher and the reconciler on the changes they act on.

        Only the worker writes the run tables, so a commit signal is every
        change; a loop's own commits do not wake it again. Self-update files
        are written by the update controller's process too, so they are
        watched.
        """
        from openprogram.host._platform import changes
        from openprogram.runtime import maintenance

        from openprogram.models.usage.ledger import ROSTER_TOPIC
        from openprogram.runtime.execution.run_control.tokens import TURN_ENDED_TOPIC

        dispatcher, reconciler = self._dispatcher_thread, self._reconciler_thread
        budget = self._budget_thread

        def on_tables(tables: tuple[str, ...]) -> None:
            here = shared.threading.current_thread()
            if here is not dispatcher and not self._DISPATCH_TABLES.isdisjoint(tables):
                self._dispatch_wake.set()
            if here is not reconciler:
                self._reconcile_wake.set()
            # A stop recorded for a running Job is delivered by the budget
            # loop, which is otherwise asleep until a budget deadline.
            if here is not budget and "commands" in tables:
                self._budget_wake.set()

        def on_usage(_sessions: tuple[str, ...]) -> None:
            # A helper's usage was written: its delegation tree's spend is
            # checked again (at most every CHECK_EVERY_S).
            if shared.threading.current_thread() is not budget:
                self._delegation_spend_changed = True
                self._budget_wake.set()

        def on_branch_free(_sessions: tuple[str, ...]) -> None:
            self._dispatch_wake.set()

        def on_maintenance(_keys: tuple[str, ...]) -> None:
            self._dispatch_wake.set()
            self._reconcile_wake.set()

        self._change_subscriptions = [
            changes.subscribe("run_tables", on_tables),
            changes.subscribe(ROSTER_TOPIC, on_usage),
            changes.subscribe(TURN_ENDED_TOPIC, on_branch_free),
        ]
        maintenance_subscription = maintenance.subscribe_changes(
            self._maintenance_state, on_maintenance)
        if maintenance_subscription is not None:
            self._change_subscriptions.append(maintenance_subscription)


    def _governance_context(self, job: shared.Job) -> shared.JobGovernanceContext:
        ledger = self._governor.ledger
        canonical_limits = getattr(self._governor, "canonical_limits", None)
        effective_limits = (
            canonical_limits(job.id)
            if canonical_limits is not None else (job.effective_limits or {})
        )
        # Capture once. Looking up the generation again when the model
        # eventually issues a request could charge a replacement attempt.
        with self._lock:
            lease_generation = self._jobs[job.id]["lease_generation"]
        return shared.JobGovernanceContext(
            job_id=job.id,
            lease_generation=lease_generation,
            budget_scope_id=job.budget_scope_id or "",
            governor=self._governor,
            ledger_identity=str(ledger._path().resolve()),
            effective_limits=tuple(sorted(effective_limits.items())),
            deadline_callback=lambda declared: self.bounded_operation_timeout(
                job.id, declared,
            ),
            activity_callback=lambda kind: self.record_job_activity(job.id, kind),
        )


    def _followup_lock(self, session_id: str) -> shared.threading.Lock:
        """The per-session follow-up lock, created on first use."""
        with self._lock:
            lk = self._followup_locks.get(session_id)
            if lk is None:
                lk = shared.threading.Lock()
                self._followup_locks[session_id] = lk
            return lk


    def get_job(self, job_id: str) -> shared.Optional[shared.Job]:
        sid = self._find_session_for_job(job_id)
        if not sid:
            return None
        return shared._store_load(sid, job_id)


    def get_job_resource_view(self, job_id: str, *, job: shared.Optional[shared.Job] = None):
        """Return the canonical resource DTO for one persisted Job.

        A caller that already read the Job gives it (``job``).
        """
        if job is None:
            job = self.get_job(job_id)
        if job is None:
            return None
        from openprogram.runtime.jobs.resource_governance import build_job_resource_view

        view = build_job_resource_view(
            job,
            ledger=self._governor.ledger,
            resolved=self._governor._limit_resolver(
                job.parent_session_id, job,
            ),
        )
        execution = self._execution_store.get_execution(job_id)
        if execution is None:
            return None
        row = self._governor.ledger.run_tables().handle.first("job_admissions", job_id=job_id)
        pending_claim = any(
            intent["kind"] == "resource.claim.intent"
            for intent in self._execution_store.list_resource_intents(
                execution_id=job_id, states=("pending", "claimed"),
            )
        )
        from openprogram.runtime.execution.model import CommandKind, CommandStatus

        pending_resume = next(
            (
                command
                for command in self._execution_store.list_commands(
                    job_id,
                    statuses=(CommandStatus.ACCEPTED, CommandStatus.APPLYING),
                )
                if command.kind in {CommandKind.CONTINUE, CommandKind.STEP}
            ),
            None,
        )
        queue_wait = None
        if row is not None and row["state"] == "queued":
            queue_state = row["queue_state"] or "queued"
            queue_wait = {
                "state": queue_state,
                "reason_code": job.reason_code,
                "since": execution.updated_at,
                "position": view.capacity.get("queue_position"),
            }
        elif pending_claim:
            queue_wait = {
                "state": "queued_resume",
                "reason_code": execution.reason_code,
                "since": execution.updated_at,
                "position": view.capacity.get("queue_position"),
            }
        elif pending_resume is not None and execution.status.value in {"paused", "queued"}:
            # The execution command and resource admission live in separate
            # durable stores.  If reconciliation moves between the two reads,
            # the accepted command is the stable proof that this execution is
            # still waiting for claim/activation rather than simply released.
            queue_wait = {
                "state": "paused_waiting_claim",
                "reason_code": execution.reason_code,
                "since": execution.updated_at,
                "position": view.capacity.get("queue_position"),
            }
        resource_state = view.resource_state
        if resource_state == "released" and queue_wait is not None:
            resource_state = queue_wait["state"]
        resource = {
            "admission_id": row["admission_id"] if row is not None else job.admission_id,
            "resource_state": resource_state,
            "queue_wait": queue_wait,
            "resource_lease_generation": row["lease_generation"] if row is not None else None,
            "owner_instance_id": row["owner_instance_id"] if row is not None else None,
            "limits": view.limits,
            "usage": view.budget,
            "reservation": None,
        }
        from openprogram.runtime.execution.projections.public import job_resource_dto

        return job_resource_dto(
            job,
            execution=execution,
            resource=resource,
            store=self._execution_store,
        )


    def release_paused_job_resource(
        self, execution_id: str, *, reason_code: str,
        attempt_id: str | None = None, generation: int | None = None,
        resource_lease_generation: int | None = None,
    ) -> None:
        """Persist and consume the exact release intent after a queued pause."""
        job = self._canonical_job(execution_id)
        if job is None or not job.admission_id:
            return
        execution = self._execution_store.get_execution(execution_id)
        if execution is None:
            return
        self._resource_saga.request_release(
            execution_id,
            admission_id=job.admission_id,
            reason_code=reason_code,
            attempt_id=attempt_id or execution.current_attempt_id,
            generation=generation if generation is not None else execution.owner_lease.get("generation"),
            resource_lease_generation=resource_lease_generation,
        )
        self._resource_saga.reconcile()


    def _release_paused_canonical_resource(self, execution) -> None:
        """Release a Job admission after any canonical paused transition."""
        self.release_paused_job_resource(
            execution.execution_id,
            reason_code="pause.canonical",
        )
        self._notify_job_waiters(execution.execution_id)


    def _queue_wait_resume(self, wait, execution) -> object | None:
        """Re-admit a resolved Job wait through the normal resource queue."""
        # Conversation executions share this database but have no Job
        # admission. Delegate to the canonical control service so a JobRunner
        # reconciliation pass cannot resolve their wait and leave the same
        # execution paused without an activator.
        if self._execution_store.get_job_agent_input(execution.execution_id) is None:
            from openprogram.runtime.execution.control import default_control_service

            control = default_control_service()
            if control is getattr(self, "_execution_control", None):
                return
            current = control.executions.get_execution(execution.execution_id)
            if current is None:
                return
            return control._resume_wait_if_required(wait=wait, execution=current)
        self.queue_job_resume(
            command_id=f"wait-resume:{wait.wait_id}:{wait.outcome}",
            execution_id=execution.execution_id,
            expected_version=execution.status_version,
            actor={"surface": "durable-wait", "wait_id": wait.wait_id},
            step=False,
        )


    def queue_job_resume(
        self,
        *,
        command_id: str,
        execution_id: str,
        expected_version: int,
        actor: dict[str, shared.Any],
        step: bool,
    ):
        """Persist a Job resume intent without leasing an attempt locally.

        The control service owns the command row; ResourceSaga later obtains a
        fenced Governor claim.  This prevents a WebSocket handler from turning
        an accepted continue into an active owner before capacity exists.
        """
        from openprogram.runtime.execution.model import CommandKind

        execution = self._execution_store.get_execution(execution_id)
        job = self._canonical_job(execution_id)
        if execution is None or job is None or not job.admission_id:
            raise RuntimeError("canonical Job admission is unavailable")
        kind = CommandKind.STEP if step else CommandKind.CONTINUE
        initial_step = step and execution.status.value == "queued"
        if not initial_step:
            command = self._execution_store.accept_command(
                command_id=command_id,
                execution_id=execution_id,
                expected_version=expected_version,
                kind=kind,
                payload={},
                actor=actor,
            )
            self._resource_saga.request_claim(
                execution_id,
                admission_id=job.admission_id,
                command_id=command_id,
                paused=True,
            )
            self._dispatch_wake.set()
        else:
            # A queued step can return its result immediately if capacity
            # permits. It uses the dispatcher's claim, budget and cleanup path.
            with self._initial_step_claim_lock:
                command = self._execution_store.accept_initial_job_step(
                    command_id=command_id,
                    execution_id=execution_id,
                    expected_version=expected_version,
                    payload={},
                    actor=actor,
                )
                self._resource_saga.request_claim(
                    execution_id,
                    admission_id=job.admission_id,
                    command_id=command_id,
                    paused=True,
                )
                self._resource_saga.reconcile()
                claim = self._claim_job(set(), execution_id)
            if claim is None:
                self._dispatch_wake.set()
            else:
                done = self._dispatch_claim(claim, set())
                if done is not None:
                    done.wait(timeout=5.0)
        latest = self._execution_store.get_execution(execution_id)
        assert latest is not None
        return self._execution_store.get_command(command_id) or command, latest


    def _broadcast_job_status(self, job: shared.Job) -> None:
        try:
            view = self.get_job_resource_view(job.id)
            resource = view.to_dict() if view is not None else None
        except Exception:
            resource = None
        shared._broadcast_job_status(job, resource)
        if shared.is_terminal(job.status) and not self._local_owner_will_project_completed(job.id):
            self._notify_job_waiters(job.id)


    def list_jobs(
        self,
        session_id: shared.Optional[str] = None,
        *,
        status_filter: shared.Optional[set[shared.JobStatus]] = None,
        limit: shared.Optional[int] = None,
    ) -> list[shared.Job]:
        if session_id:
            return shared._store_list(session_id, status_filter=status_filter, limit=limit)
        # Every session that had a Job; when only open ones are asked for, those that have one.
        from openprogram.state.store import default_store
        store = default_store()
        if not store.root_path.exists():
            return []
        out: list[shared.Job] = []
        only_open = status_filter is not None and not any(map(shared.is_terminal, status_filter))
        for sid in store.catalog.with_document("jobs.json", open=only_open):
            out.extend(shared._store_list(sid, status_filter=status_filter))
        out.sort(key=lambda t: t.created_at or 0, reverse=True)
        if limit is not None:
            out = out[:limit]
        return out


    def await_job(self, job_id: str, timeout: shared.Optional[float] = None) -> shared.Optional[shared.Job]:
        """Block the calling thread until the job reaches terminal.

        Returns the final Job. Returns None on unknown job. Returns
        the current (possibly non-terminal) entity on timeout.
        """
        cur = self.get_job(job_id)
        if cur is None:
            return None
        if shared.is_terminal(cur.status):
            self._await_local_settle(job_id, None if timeout is None else time.monotonic() + timeout)
            return self.get_job(job_id)
        with self._lock:
            done = self._done_events.get(job_id)
        if done is None:
            # Lost track (process restart with persisted job) — poll.
            wait_budget = 60.0 if timeout is None else timeout
            deadline = time.monotonic() + wait_budget
            while time.monotonic() < deadline:
                cur = self.get_job(job_id)
                if cur is not None and shared.is_terminal(cur.status):
                    return cur
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                time.sleep(min(0.5, remaining))
            return self.get_job(job_id)
        done.wait(timeout=timeout)
        return self.get_job(job_id)


    def subscribe_job_events(
        self,
        job_ids: Iterable[str] | None,
        callback: shared.Callable[[str], None],
    ) -> shared.Callable[[], None]:
        """Subscribe to terminal/stopped notifications for ``job_ids`` (or all jobs if None).

        Returns an idempotent unsubscribe closure.
        """
        targets = frozenset(str(jid) for jid in job_ids if jid) if job_ids is not None else None
        with self._lock:
            self._terminal_waiter_seq += 1
            token = self._terminal_waiter_seq
            self._terminal_waiters[token] = (targets, callback)

        def _unsubscribe() -> None:
            with self._lock:
                self._terminal_waiters.pop(token, None)

        return _unsubscribe


    def _notify_job_waiters(self, job_id: str) -> None:
        """Wake every waiter watching ``job_id`` (or every waiter when ``job_id == ""``)."""
        with self._lock:
            if not self._terminal_waiters:
                return
            callbacks = [
                cb
                for targets, cb in self._terminal_waiters.values()
                if not job_id or targets is None or job_id in targets
            ]
        for cb in callbacks:
            try:
                cb(job_id)
            except Exception:
                shared._log.debug("job terminal waiter callback failed for %s", job_id, exc_info=True)


    def await_jobs(
        self,
        job_ids: Iterable[str],
        *,
        timeout: shared.Optional[float] = None,
        wait_all: bool = False,
        cancel_event: shared.Any = None,
        steer_event: shared.Any = None,
        execution_id: str | None = None,
    ) -> dict[str, shared.Any]:
        """Event-driven synchronous barrier over ``job_ids`` with zero polling."""
        ordered_ids = tuple(dict.fromkeys(str(j).strip() for j in job_ids if str(j).strip()))
        started = time.monotonic()
        if not ordered_ids:
            return {
                "wake_reason": "no_active_jobs",
                "completed": [],
                "stopped": [],
                "still_running": [],
                "unknown": [],
                "elapsed_ms": 0,
            }
        wake = shared.threading.Event()
        cleanups = _bind_wait_subscriptions(
            self,
            ordered_ids,
            lambda _src: wake.set(),
            loop=None,
            cancel_event=cancel_event,
            steer_event=steer_event,
            execution_id=execution_id,
        )
        deadline = None if timeout is None else (started + max(0.0, float(timeout)))
        wake_reason = "timeout"
        completed: list[shared.Job] = []
        stopped: list[tuple[shared.Job, shared.Any]] = []
        running: list[shared.Job] = []
        unknown: list[str] = []
        try:
            while True:
                wake.clear()
                if _is_cancel_triggered(cancel_event):
                    completed, stopped, running, unknown = _snapshot_jobs_sync(self, ordered_ids)
                    wake_reason = "cancelled"
                    break
                if steer_event is not None and getattr(steer_event, "is_set", None) and steer_event.is_set():
                    completed, stopped, running, unknown = _snapshot_jobs_sync(self, ordered_ids)
                    wake_reason = "steer"
                    break
                if execution_id:
                    sig = _check_execution_control_signal(execution_id)
                    if sig is not None:
                        completed, stopped, running, unknown = _snapshot_jobs_sync(self, ordered_ids)
                        wake_reason = sig
                        break
                completed, stopped, running, unknown = _snapshot_jobs_sync(self, ordered_ids)
                if not completed and not stopped and not running:
                    wake_reason = "unknown"
                    break
                if not running:
                    wake_reason = "all_completed"
                    break
                if not wait_all and (completed or stopped):
                    wake_reason = "completed"
                    break
                if self._shutdown_event.is_set():
                    wake_reason = "cancelled"
                    break
                if deadline is not None:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        wake_reason = "timeout"
                        break
                else:
                    remaining = None
                if not wake.wait(timeout=remaining):
                    completed, stopped, running, unknown = _snapshot_jobs_sync(self, ordered_ids)
                    if not running:
                        wake_reason = "all_completed"
                    elif not wait_all and (completed or stopped):
                        wake_reason = "completed"
                    else:
                        wake_reason = "timeout"
                    break
        finally:
            _run_cleanups(cleanups)
        return {
            "wake_reason": wake_reason,
            "completed": completed,
            "stopped": stopped,
            "still_running": running,
            "unknown": unknown,
            "elapsed_ms": int(round((time.monotonic() - started) * 1000)),
        }


    async def await_jobs_async(
        self,
        job_ids: Iterable[str],
        *,
        timeout: shared.Optional[float] = None,
        wait_all: bool = False,
        cancel_event: shared.Any = None,
        steer_event: shared.Any = None,
        execution_id: str | None = None,
    ) -> dict[str, shared.Any]:
        """Event-driven asyncio barrier over ``job_ids`` with zero polling.

        Wakes immediately when ANY target job finishes (or ALL when ``wait_all=True``),
        a user mid-turn steer or cancel arrives, or ``timeout`` expires.
        """
        ordered_ids = tuple(dict.fromkeys(str(j).strip() for j in job_ids if str(j).strip()))
        started = time.monotonic()
        if not ordered_ids:
            return {
                "wake_reason": "no_active_jobs",
                "completed": [],
                "stopped": [],
                "still_running": [],
                "unknown": [],
                "elapsed_ms": 0,
            }

        loop = shared.asyncio.get_running_loop()
        wake = shared.asyncio.Event()

        def _signal(_source: str) -> None:
            try:
                running_loop = shared.asyncio.get_running_loop()
            except RuntimeError:
                running_loop = None
            if running_loop is loop:
                wake.set()
            elif not loop.is_closed():
                with suppress(RuntimeError):
                    loop.call_soon_threadsafe(wake.set)

        cleanups = _bind_wait_subscriptions(
            self,
            ordered_ids,
            _signal,
            loop=loop,
            cancel_event=cancel_event,
            steer_event=steer_event,
            execution_id=execution_id,
        )
        # Also await asyncio.Event objects directly so plain .set() without
        # wakeups.fire() wakes on the very next event-loop tick.
        event_tasks: list[shared.asyncio.Task] = []
        for ev, label in ((cancel_event, "cancel"), (steer_event, "steer")):
            if isinstance(ev, shared.asyncio.Event):
                if ev.is_set():
                    wake.set()
                else:
                    task = loop.create_task(ev.wait())
                    task.add_done_callback(lambda _t, lbl=label: _signal(lbl))
                    event_tasks.append(task)

        deadline = None if timeout is None else (started + max(0.0, float(timeout)))
        wake_reason = "timeout"
        completed: list[shared.Job] = []
        stopped: list[tuple[shared.Job, shared.Any]] = []
        running: list[shared.Job] = []
        unknown: list[str] = []
        try:
            while True:
                wake.clear()
                if _is_cancel_triggered(cancel_event):
                    completed, stopped, running, unknown = await shared.asyncio.to_thread(
                        _snapshot_jobs_sync, self, ordered_ids,
                    )
                    wake_reason = "cancelled"
                    break
                if steer_event is not None and getattr(steer_event, "is_set", None) and steer_event.is_set():
                    completed, stopped, running, unknown = await shared.asyncio.to_thread(
                        _snapshot_jobs_sync, self, ordered_ids,
                    )
                    wake_reason = "steer"
                    break
                if execution_id:
                    sig = await shared.asyncio.to_thread(
                        _check_execution_control_signal, execution_id,
                    )
                    if sig is not None:
                        completed, stopped, running, unknown = await shared.asyncio.to_thread(
                            _snapshot_jobs_sync, self, ordered_ids,
                        )
                        wake_reason = sig
                        break
                completed, stopped, running, unknown = await shared.asyncio.to_thread(
                    _snapshot_jobs_sync, self, ordered_ids,
                )
                if not completed and not stopped and not running:
                    wake_reason = "unknown"
                    break
                if not running:
                    wake_reason = "all_completed"
                    break
                if not wait_all and (completed or stopped):
                    wake_reason = "completed"
                    break
                if self._shutdown_event.is_set():
                    wake_reason = "cancelled"
                    break
                if deadline is not None:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        wake_reason = "timeout"
                        break
                else:
                    remaining = None
                try:
                    if remaining is None:
                        await wake.wait()
                    else:
                        await shared.asyncio.wait_for(wake.wait(), timeout=remaining)
                except shared.asyncio.TimeoutError:
                    completed, stopped, running, unknown = await shared.asyncio.to_thread(
                        _snapshot_jobs_sync, self, ordered_ids,
                    )
                    if not running:
                        wake_reason = "all_completed"
                    elif not wait_all and (completed or stopped):
                        wake_reason = "completed"
                    else:
                        wake_reason = "timeout"
                    break
        finally:
            for task in event_tasks:
                if not task.done():
                    task.cancel()
                    with suppress(shared.asyncio.CancelledError):
                        await task
            _run_cleanups(cleanups)

        return {
            "wake_reason": wake_reason,
            "completed": completed,
            "stopped": stopped,
            "still_running": running,
            "unknown": unknown,
            "elapsed_ms": int(round((time.monotonic() - started) * 1000)),
        }


    def await_job_durable(
        self,
        job_id: str,
        *,
        timeout: shared.Optional[float] = None,
        on_poll: shared.Callable[[], None] | None = None,
    ) -> shared.Optional[shared.Job]:
        """Wait on JobStore state that another worker process can update.

        A Job whose execution stopped without finishing (paused, or waiting for
        an operation of unknown outcome to be reconciled) also ends the wait:
        nothing runs it until someone acts, so the caller hears now, not at
        its tool timeout."""
        deadline = time.monotonic() + timeout if timeout is not None else None
        next_check = 0.0
        sleep_s = 0.05
        while True:
            job = self.get_job(job_id)
            if job is None:
                return job
            if shared.is_terminal(job.status):
                self._await_local_settle(job_id, deadline)
                return self.get_job(job_id)
            now = time.monotonic()
            if now >= next_check:
                next_check = now + 1.0
                if self.stopped_execution(job_id) is not None:
                    return job
            if deadline is not None and now >= deadline:
                return job
            if on_poll is not None:
                on_poll()
            with self._lock:
                done = self._done_events.get(job_id)
            wait_s = sleep_s
            if deadline is not None:
                wait_s = min(wait_s, max(0.0, deadline - time.monotonic()))
            if done is not None:
                done.wait(timeout=wait_s)
            else:
                time.sleep(wait_s)
                sleep_s = min(sleep_s * 1.5, 0.5)


    def _await_local_settle(self, job_id: str, deadline: shared.Optional[float]) -> None:
        """Wait while this process's runner is still ending a Job whose
        terminal status is already written.

        The runner writes the status first, then settles the attach card and
        queues the notice, then sets the Job's done event. A caller that goes
        on from the status alone races that work: it writes the same card
        and its turn reads it. A Job another process runs is not waited for.
        """
        with self._lock:
            entry = self._jobs.get(job_id)
            done = self._done_events.get(job_id)
            local = entry is not None and (
                entry.get("future") is not None or entry.get("attempt_id") is not None)
        if done is None or not local:
            return
        while not done.wait(0.05):
            with self._lock:
                if self._done_events.get(job_id) is not done:
                    return
            if deadline is not None and time.monotonic() >= deadline:
                return


    def stopped_execution(self, job_id: str):
        """The Job's execution when it is stopped short of finishing and idle."""
        try:
            execution = self._execution_store.get_execution(job_id)
        except Exception:
            return None
        if (execution is not None and execution.current_attempt_id is None
                and execution.status.value in {"paused", "reconciliation_required"}):
            return execution
        return None


    def retire_external_waiter(self, job_id: str) -> None:
        """Drop local wait state after another process completed the job."""
        with self._lock:
            entry = self._jobs.get(job_id)
            if entry is None or entry.get("future") is not None:
                return
            self._jobs.pop(job_id, None)
            done = self._done_events.pop(job_id, None)
        if done is not None:
            done.set()
        self._notify_job_waiters(job_id)


    @contextmanager
    def claim_only(self, job_id: str):
        """Temporarily restrict this runner to one direct synchronous job."""
        with self._claim_scope_lock:
            if self._claim_only_job_id is not None:
                raise RuntimeError("a direct claim scope is already active")
            self._claim_only_job_id = job_id
            self._dispatch_wake.set()
            try:
                yield
            finally:
                self._claim_only_job_id = None
                self._dispatch_wake.set()


    def record_job_activity(self, job_id: str, activity_kind: str) -> bool:
        with self._lock:
            entry = self._jobs.get(job_id)
            lease_generation = (
                entry.get("lease_generation") if entry is not None else None
            )
        if lease_generation is None:
            return False
        recorded = self._governor.record_activity(
            job_id,
            owner_instance_id=self._instance_id,
            lease_generation=lease_generation,
            activity_kind=activity_kind,
        )
        if not recorded:
            return False
        lineage = [job_id]
        current = self.get_job(job_id)
        seen = {job_id}
        while current is not None and current.parent_job_id:
            parent_id = current.parent_job_id
            if parent_id in seen:
                break
            seen.add(parent_id)
            lineage.append(parent_id)
            current = self.get_job(parent_id)
        now = self._monotonic()
        with self._lock:
            for lineage_job_id in lineage:
                entry = self._jobs.get(lineage_job_id)
                if entry is not None and entry.get("started_monotonic") is not None:
                    entry["last_activity_monotonic"] = now
        return True


    def _finalize_job_status(
        self,
        session_id: str,
        job_id: str,
        lease_generation: int,
        status: shared.JobStatus,
        reason_code: str,
        *,
        attempt_id: str | None = None,
        attempt_generation: int | None = None,
        **fields: shared.Any,
    ) -> shared.Optional[shared.Job]:
        terminal: dict[str, shared.Job] = {}
        canonical_completion = None
        if attempt_id is not None and attempt_generation is not None:
            try:
                canonical_completion = self._finish_canonical_attempt(
                    job_id,
                    attempt_id,
                    attempt_generation,
                    status,
                    reason_code,
                )
            except Exception:
                return None
            if canonical_completion.execution.status.value == "cancelled":
                status = shared.JobStatus.CANCELLED
                reason_code = self._canonical_cancel_reason(job_id) or reason_code
        terminal_fields = shared._terminal_fields(
            status,
            reason_code,
            head_id=fields.get("head_id"),
            result_text=fields.get("result_text"),
            error=fields.get("error"),
        )
        try:
            self._governor.finalize_job(
                job_id, reason_code,
                owner_instance_id=self._instance_id,
                lease_generation=lease_generation,
                terminal_fields=terminal_fields,
                mutate=lambda staged_fields: terminal.setdefault(
                    "job", shared._store_write_terminal(
                        session_id, job_id, staged_fields,
                    ),
                ),
            )
        except ValueError:
            return None
        if canonical_completion is not None:
            self._project_canonical_terminal(
                canonical_completion.execution,
                terminal_fields=terminal_fields,
            )
        return terminal.get("job")


    def _finish_canonical_attempt(
        self,
        job_id: str,
        attempt_id: str,
        attempt_generation: int,
        status: shared.JobStatus,
        reason_code: str,
    ):
        from openprogram.runtime.execution import ExecutionStatus

        target = {
            shared.JobStatus.COMPLETED: ExecutionStatus.COMPLETED,
            shared.JobStatus.CANCELLED: ExecutionStatus.CANCELLED,
            shared.JobStatus.ERRORED: ExecutionStatus.FAILED,
        }[status]
        execution = self._execution_store.get_execution(job_id)
        if execution is None:
            raise RuntimeError(f"canonical execution {job_id!r} is missing")
        command_id = None
        cancel_command = self._execution_store.get_command(
            f"execution-cancel:{job_id}",
        )
        if (
            cancel_command is not None
            and cancel_command.status.value == "applying"
            and execution.status.value == "cancelling"
        ):
            target = ExecutionStatus.CANCELLED
            reason_code = cancel_command.payload.get("reason_code") or reason_code
            command_id = cancel_command.command_id
        return self._execution_control.finish_attempt(
            attempt_id=attempt_id,
            generation=attempt_generation,
            expected_execution_version=execution.status_version,
            target=target,
            outcome=reason_code,
            command_id=command_id,
            reason_code=reason_code,
        )


    def bounded_operation_timeout(
        self,
        job_id: str,
        declared_timeout: float | None,
        *,
        preemptibility: str = "async",
    ) -> float | None:
        if declared_timeout is not None and declared_timeout <= 0:
            raise ValueError("declared timeout must be positive")
        with self._lock:
            entry = self._jobs.get(job_id)
            snapshot = dict(entry) if entry is not None else None
        if snapshot is not None and snapshot.get("time_limits") is not None:
            runtime_limit, idle_limit = snapshot["time_limits"]
        else:
            runtime_limit, idle_limit = self._governor.job_time_limits(job_id)
        strict = runtime_limit is not None or idle_limit is not None
        if strict and preemptibility not in {"async", "process"}:
            raise shared.NonPreemptibleOperation(
                "error.nonpreemptible_operation: strict time-budget job "
                "cannot start an operation without a guaranteed stop boundary",
            )
        bounds = [] if declared_timeout is None else [float(declared_timeout)]
        if snapshot is not None and snapshot.get("started_monotonic") is not None:
            now = self._monotonic()
            if runtime_limit is not None:
                bounds.append(max(
                    0.0, float(runtime_limit) - (
                        now - snapshot["started_monotonic"]
                    ),
                ))
            if idle_limit is not None:
                bounds.append(max(
                    0.0, float(idle_limit) - (
                        now - snapshot["last_activity_monotonic"]
                    ),
                ))
        if strict and not bounds:
            raise shared.NonPreemptibleOperation(
                "strict time-budget job requires a live bounded operation",
            )
        return min(bounds) if bounds else None


    def operation_timeout_reason(
        self, job_id: str, declared_timeout: float | None,
    ) -> str | None:
        with self._lock:
            entry = self._jobs.get(job_id)
            snapshot = dict(entry) if entry is not None else None
        if snapshot is None or snapshot.get("started_monotonic") is None:
            return None
        runtime_limit, idle_limit = snapshot.get("time_limits", (None, None))
        now = self._monotonic()
        candidates: list[tuple[float, str]] = []
        if declared_timeout is not None:
            candidates.append((float(declared_timeout), "error.operation_timeout"))
        if runtime_limit is not None:
            candidates.append((max(
                0.0,
                float(runtime_limit) - (now - snapshot["started_monotonic"]),
            ), "budget.runtime_exhausted"))
        if idle_limit is not None:
            candidates.append((max(
                0.0,
                float(idle_limit) - (now - snapshot["last_activity_monotonic"]),
            ), "budget.idle_exhausted"))
        return min(candidates, default=(0.0, None), key=lambda item: item[0])[1]


    def shutdown(self, wait: bool = True) -> None:
        """Tear down the pool. Used in tests / process shutdown."""
        self._shutdown_event.set()
        self._notify_job_waiters("")
        for unsubscribe in getattr(self, "_change_subscriptions", ()):
            unsubscribe()
        # The loops wake on the event; a waiting caller also outlasts one
        # slow iteration (a store write on a loaded runner), process exit
        # does not.
        join_timeout = 30.0 if wait else 1.0
        self._dispatcher_thread.join(timeout=join_timeout)
        self._reconciler_thread.join(timeout=join_timeout)
        self._budget_thread.join(timeout=join_timeout)
        try:
            self._pool.shutdown(wait=wait, cancel_futures=True)
        except TypeError:
            # Python 3.8 fallback (no cancel_futures kwarg).
            self._pool.shutdown(wait=wait)
        finally:
            with shared._RUNNERS_BY_EXECUTION_LOCK:
                if shared._RUNNERS_BY_EXECUTION_PATH.get(str(self._execution_store.path)) is self:
                    shared._RUNNERS_BY_EXECUTION_PATH.pop(str(self._execution_store.path), None)
            if self._owns_governor:
                try:
                    self._governor.ledger.close()
                except Exception:
                    # Shutdown cleanup; the process is releasing the ledger anyway.
                    shared._log.debug("governor ledger not closed", exc_info=True)

