"""AgentProductionDriver finalization operations."""
from __future__ import annotations

import logging
import time
from collections.abc import Iterator
from contextlib import contextmanager
from typing import TYPE_CHECKING

from openprogram.runtime.conversation.production_driver import shared
from openprogram.runtime.execution.control.service import RuntimeControlService
from openprogram.runtime.execution.attempts import (
    AttemptRecord,
    AttemptStore,
)
from openprogram.runtime.execution.model import (
    CommandKind,
    CommandStatus,
    TERMINAL_EXECUTION_STATUSES,
)
from openprogram.runtime.execution.model import ExecutionStatus
from openprogram.runtime.execution.store.store import ExecutionStore

if TYPE_CHECKING:
    from openprogram.runtime.conversation.turn_runtime.completion import TurnClose

_log = logging.getLogger(__name__)


FINISH_RETRIES = 8
#: How long the first and the longest wait are once those tries have failed.
FINISH_BACKOFF_SECONDS = (0.5, 30.0)


def _readable_failure(result: shared.Any) -> str | None:
    error = result.get("error") if isinstance(result, shared.Mapping) else getattr(result, "error", None)
    return str(error) if error else None


class FinalizationOperations:
    def _finish_attempt(
        self,
        attempt: AttemptRecord,
        result: shared.Any,
        cancel_event: shared.threading.Event,
        *,
        failure_reason: str | None = None,
        close: "TurnClose | None" = None,
    ) -> None:
        """Record how the attempt ended, then have its turn announce it (``close``).

        An attempt that was paused or replaced meanwhile has no ending of its
        own; its close is dropped.
        """
        if getattr(result, "_execution_safe_point_handoff", False):
            return
        self._record_until_written(
            attempt, cancel_event,
            lambda: self._write_ending(attempt, result, cancel_event, failure_reason, close),
        )

    def _record_until_written(
        self, attempt: AttemptRecord, cancel_event: shared.threading.Event, write: shared.Callable[[], None],
    ) -> None:
        """Call ``write`` until it does not raise, or the Worker stops.

        Until then the execution counts as running: the conversation takes no
        other message, and shows this turn as unfinished. A refusal is usually
        the execution moving under this owner, such as a stop landing now;
        ``write`` decides again from what it is. A store that cannot be
        written is asked again with growing delays, in this thread, and right
        after a stop; each refusal is told to the clients, so a command that
        waits for the turn does not wait for ever. A stopping Worker leaves the ending to the recovery of
        the next one.
        """
        from openprogram.runtime.conversation.run_control import is_worker_stopping, woken_by_stop

        error: Exception | None = None
        with woken_by_stop(cancel_event) as woken:
            for _ in range(FINISH_RETRIES):
                try:
                    return write()
                except Exception as exc:
                    _log.debug("finish of %s will be decided again", attempt.execution_id, exc_info=True)
                    error = exc
                time.sleep(0.05)
            _log.error("end of execution %s attempt %s could not be recorded; it is tried again",
                       attempt.execution_id, attempt.attempt_id, exc_info=error)
            self._tell_ending_refused(attempt.execution_id, error)
            delay, longest = FINISH_BACKOFF_SECONDS
            while not is_worker_stopping():
                woken.wait(delay)
                woken.clear()
                if is_worker_stopping():
                    return
                try:
                    return write()
                except Exception as exc:
                    _log.debug("end of %s refused again", attempt.execution_id, exc_info=True)
                    self._tell_ending_refused(attempt.execution_id, exc)
                delay = min(delay * 2, longest)

    def _tell_ending_refused(self, execution_id: str, error: Exception | None) -> None:
        """Send the execution as it is, still running, with why its end is not recorded."""
        from openprogram.runtime.execution.projections.public import execution_snapshot, execution_update_frame

        if self.event_sink is None:
            return
        try:
            store = self._control_service().executions
            execution = store.get_execution(execution_id)
            if execution is None or execution.status in TERMINAL_EXECUTION_STATUSES:
                return
            snapshot = execution_snapshot(execution, store=store).to_dict()
            self.event_sink(execution_update_frame(snapshot, {
                "execution_id": execution_id,
                "next_sequence": int(snapshot.get("event_sequence") or 0) + 1,
                "snapshot_status_version": execution.status_version,
            }, data={"ending_refused": str(error) or type(error).__name__}))
        except Exception:
            # A store that cannot be read either is asked again with the next try.
            _log.debug("refused end of %s not told", execution_id, exc_info=True)

    def _write_ending(
        self,
        attempt: AttemptRecord,
        result: shared.Any,
        cancel_event: shared.threading.Event,
        failure_reason: str | None,
        close: "TurnClose | None",
    ) -> None:
        """Decide this attempt's ending from the current record and write it.
        Raises what stopped the write; returns when nothing is left to write."""
        from openprogram.runtime.conversation.run_control import is_worker_stopping

        key = (attempt.execution_id, attempt.attempt_id, attempt.generation)
        with self._handles_lock:
            if key in self._finished:
                return
        service = self._control_service()
        execution = service.executions.get_execution(attempt.execution_id)
        if execution is None or execution.status in TERMINAL_EXECUTION_STATUSES:
            self._close_ended_turn(attempt.execution_id, close)
            self._settle_finish(key, result)
            return
        if not self._owns(execution, attempt):
            # A safe point already ended this owner; its late return
            # must not manufacture a terminal completion.
            return
        cancelled = cancel_event.is_set() or execution.status is ExecutionStatus.CANCELLING
        if cancelled and execution.status is not ExecutionStatus.CANCELLING:
            # terminate() is only a physical signal. Without a recorded
            # cancelling intent, owner recovery is the terminal path. The run
            # was stopped, so no restart continues it unless the Worker stops.
            self._write_owner_loss(attempt, close, continuable=is_worker_stopping())
            return
        failed = bool(getattr(result, "failed", False))
        if isinstance(result, shared.Mapping):
            failed = failed or bool(
                result.get("error") or result.get("killed") or result.get("page_cleanup_failed")
            )
        if cancelled:
            target, outcome = ExecutionStatus.CANCELLED, "cancelled"
            reason_code = execution.reason_code or "cancelled"
        elif failed:
            target, outcome = ExecutionStatus.FAILED, "failed"
            reason_code = failure_reason or getattr(result, "error_reason", None) or "agent_runner_error"
        else:
            target, outcome, reason_code = ExecutionStatus.COMPLETED, "completed", None
        failure_text = None if cancelled or not failed else _readable_failure(result)
        with self._handles_lock:
            command_id = self._cancel_commands.get(key)
        if cancelled:
            # A cancel may land after this owner computed its result.
            command_id = self._current_cancel_command_id(
                service.executions, execution.execution_id, fallback=command_id,
            )
        with self._announced_by(attempt.execution_id, close):
            service.finish_attempt(
                attempt_id=attempt.attempt_id,
                generation=attempt.generation,
                expected_execution_version=execution.status_version,
                target=target,
                outcome=outcome,
                command_id=command_id,
                reason_code=reason_code,
                failure_text=failure_text,
            )
        # Left when another thread was settling this execution meanwhile.
        self._close_ended_turn(attempt.execution_id, close)
        self._settle_finish(key, result)

    @staticmethod
    def _owns(execution: shared.Any, attempt: AttemptRecord) -> bool:
        return (execution.status is not ExecutionStatus.PAUSED
                and execution.current_attempt_id == attempt.attempt_id
                and execution.owner_lease.get("generation") == attempt.generation)

    @staticmethod
    @contextmanager
    def _announced_by(execution_id: str, close: "TurnClose | None") -> Iterator[None]:
        """Whoever settles this execution's ending inside runs ``close`` first."""
        from openprogram.runtime.execution.event_effects import discard_live_close, register_live_close

        if not close:
            yield
            return

        def run(_execution: shared.Any) -> None:
            close.run()

        register_live_close(execution_id, run)
        try:
            yield
        finally:
            discard_live_close(execution_id, run)

    def _close_ended_turn(self, execution_id: str, close: "TurnClose | None") -> None:
        """Run the close of a turn whose execution has ended, if nobody has:
        a stop it did not answer in time may have ended it."""
        from openprogram.runtime.conversation.run_control import is_worker_stopping
        from openprogram.runtime.execution.event_effects import settle_ending

        with self._announced_by(execution_id, close):
            while close and not is_worker_stopping():
                try:
                    if settle_ending(self._control_service().executions, execution_id):
                        return
                except Exception:
                    # The ending is recorded; the event thread applies the rest.
                    _log.warning("ending of execution %s settled later", execution_id, exc_info=True)
                    return
                # Another thread is settling it right now.
                time.sleep(0.01)

    def _settle_finish(self, key: tuple[str, str, int], result: shared.Any = None) -> None:
        # Read before the attempt counts as finished: a read that fails is tried again.
        execution = self.executions.get_execution(key[0]) if self.executions is not None else None
        with self._handles_lock:
            self._finished.add(key)
            self._cancel_commands.pop(key, None)
        if execution is None or execution.status not in TERMINAL_EXECUTION_STATUSES:
            return
        from openprogram.runtime.events.turn_performance import settled
        settled(execution)
        if self.run_ended is not None:
            try:
                self.run_ended(self.executions, execution, result)
            except Exception:
                shared._log.exception("end of run %s not reported", key[0])
        # What Programs settle when a turn ends (a busy or unavailable Goal
        # is retried until the notice lands).
        from openprogram.runtime.conversation import turn_hooks
        for settle in turn_hooks.handlers("turn_finished"):
            settle(self.executions, execution)
        # After them: a Goal's own count of continuations is settled by now.
        from openprogram.runtime.conversation import limit_continuation
        limit_continuation.turn_finished(self.executions, execution)

    @staticmethod
    def _current_cancel_command_id(
        executions: ExecutionStore,
        execution_id: str,
        *,
        fallback: str | None,
    ) -> str | None:
        """Return the applying cancel command for the current execution."""
        commands = executions.list_commands(
            execution_id,
            statuses=(CommandStatus.APPLYING,),
            kinds=(CommandKind.CANCEL,),
        )
        if commands:
            return commands[0].command_id
        if fallback:
            command = executions.get_command(fallback)
            if (
                command is not None
                and command.execution_id == execution_id
                and command.kind is CommandKind.CANCEL
                and command.status is CommandStatus.APPLYING
            ):
                return command.command_id
        return None

    def _recover_owner_loss(
        self,
        attempt: AttemptRecord,
        cancel_event: shared.threading.Event | None = None,
        *,
        close: "TurnClose | None" = None,
    ) -> None:
        """Report that the turn's runner is gone without an outcome.

        That is the process ending under it, so the next Worker may continue
        the turn; a runner that fails while the Worker goes on reports its
        failure through ``_finish_attempt``.
        """
        def write() -> None:
            execution = self._control_service().executions.get_execution(attempt.execution_id)
            if execution is None or execution.status in TERMINAL_EXECUTION_STATUSES:
                self._close_ended_turn(attempt.execution_id, close)
            elif self._owns(execution, attempt):
                self._write_owner_loss(attempt, close)

        self._record_until_written(attempt, cancel_event or shared.threading.Event(), write)

    def _write_owner_loss(self, attempt: AttemptRecord, close: "TurnClose | None", *,
                          continuable: bool = True) -> None:
        """Record the owner loss. Left paused for a restart, the turn has not
        ended and its close is dropped."""
        from openprogram.runtime.execution.event_effects import settling

        # Held so that the event thread announces the ending after the close.
        with settling(self._control_service().executions, attempt.execution_id):
            self._control_service().recover_owner_loss(
                attempt.execution_id,
                attempt_id=attempt.attempt_id,
                generation=attempt.generation,
                continuable=continuable,
            )
            self._close_ended_turn(attempt.execution_id, close)

    def _control_service(self) -> RuntimeControlService:
        if self.control_service is None:
            if self.executions is None:
                raise shared.AgentDriverError("store_required", "execution store is required")
            self.control_service = RuntimeControlService(
                self.executions,
                AttemptStore(self.executions),
                registry=self._new_registry(),
            )
        return self.control_service
