"""Worker-restart continuation through durable canonical events and commands."""

from __future__ import annotations

import asyncio
import json
import logging
from time import monotonic, time

from ..attempts import BranchBusy
from ..model import RESTART_NOT_CONTINUED, TERMINAL_EXECUTION_STATUSES, CommandStatus, ExecutionStatus
from ..process_owner import owned_by_another_process, process_owner_may_be_alive

_log = logging.getLogger(__name__)
_REQUEST = "execution.restart.requested"
_SETTLED = "execution.restart.settled"
_SHUTDOWN_PAUSE = "worker-restart:pause:"
_CHECK_IN_SPEAKER = "runtime/always_on"
_AUTOMATIC_SPEAKERS = frozenset({_CHECK_IN_SPEAKER, "runtime/scheduler"})
_PAUSED_BY_RESTART = frozenset({"restart_recoverable", "restart_pending"})
#: How long an open intent counts as undecided after it was first asked about
#: or after a pass last found it waiting for another run. Passes are at most
#: a minute apart; past this nothing is known to be deciding it.
_DECISION_SECS = 120.0
#: When each open intent, ``(execution_id, sequence)``, stops counting as
#: undecided in this process (``monotonic``).
_undecided_until: dict[tuple[str, int | None], float] = {}


def _request_sequence(row) -> object:
    """The restart request a settled event answers."""
    payload = json.loads(row["payload_json"])
    return payload.get("request_sequence") if isinstance(payload, dict) else None


def window_seconds() -> int:
    """-1 preserves run intent indefinitely; zero is an explicit opt-out."""
    from openprogram.state.user.config import read_config

    settings = read_config().get("execution", {})
    if not isinstance(settings, dict):
        return 0
    value = settings.get("auto_resume_window_seconds", -1)
    return value if type(value) is int and value >= -1 else 0


def resume_deadline(interrupted_at: float, seconds: int) -> float | None:
    return None if seconds == -1 else interrupted_at + seconds


def record_intent(
    store, connection, execution, *, interrupted_at, seconds, pause_command_id=None, mode="checkpoint"
):
    """Called inside the transaction owning the interruption/pause intent."""
    store._append_event(
        connection,
        execution_id=execution.execution_id,
        execution_version=execution.status_version,
        kind=_REQUEST,
        payload=dict(
            interrupted_at=interrupted_at,
            resume_before=resume_deadline(interrupted_at, seconds),
            expected_version=execution.status_version,
            pause_command_id=pause_command_id,
            mode=mode,
        ),
        created_at=time(),
    )


def turn_head(service, connection, execution):
    """(state, place) of where the execution's turn can go on from, or None.

    That is everything it has recorded, short of a failed response at the
    end: taken for the turn's answer, it would end the turn with an empty
    reply, so the model is asked again.
    """
    if not execution.session_id:
        return None
    from ..turn_record import TURN_REF, latest_place, load_turn, place_to_ask_again

    head = execution.checkpoint_head_id or execution.source_checkpoint_id
    checkpoint = service.checkpoints._get(connection, head) if head else None
    base = checkpoint.state_refs.get(TURN_REF) if checkpoint is not None else None
    place = latest_place(execution.session_id, execution.execution_id, base)
    if place is None:
        return None
    state = load_turn(execution.session_id, place)
    last = state.last
    if last is not None and last.failed and last.execution_id == place["execution_id"]:
        place = place_to_ask_again(state, place)
        state = load_turn(execution.session_id, place)
    return state, place


def head_names(service, connection, execution, place) -> bool:
    """Whether the last checkpoint of an execution is this place of its turn."""
    from ..turn_record import TURN_REF

    head = execution.checkpoint_head_id
    checkpoint = service.checkpoints._get(connection, head) if head else None
    return checkpoint is not None and checkpoint.state_refs.get(TURN_REF) == place


def publish_position(service, connection, execution, head, seconds) -> bool:
    """Name the turn's last recorded step as the place to resume from."""
    from ..turn_record import manifest_fields

    if head is None or not head[0].has_decision or execution.current_attempt_id is None:
        return False
    attempt = connection.get("attempts", execution.current_attempt_id)
    if attempt is None or attempt["status"] != "active":
        return False
    kind, frontier, refs = manifest_fields(head[0], head[1], restart_window_seconds=seconds)
    if kind not in execution.capabilities.safe_point_kinds:
        return False
    service.checkpoints._publish_in_transaction(
        connection, execution_id=execution.execution_id,
        expected_version=execution.status_version, revision_id=execution.revision_id,
        parent_checkpoint_id=execution.checkpoint_head_id, frontier=frontier, state_refs=refs,
        completed_actions=(), effect_receipts=(), child_frontier={}, pending_command_ids=(),
        created_by_attempt_id=execution.current_attempt_id, owner_lost=True,
    )
    return True


def crash_checkpoint(service, connection, execution, head):
    """Publish where an ownerless turn stood, when it may resume on its own."""
    seconds = window_seconds()
    if not execution.capabilities.pause or seconds == 0:
        return None
    if not publish_position(service, connection, execution, head, seconds):
        return None
    attempt = service.attempts._require(connection, execution.current_attempt_id)
    return max(attempt.updated_at, execution.updated_at), seconds


def _service(runner, execution_id):
    if runner._execution_store.get_job_agent_input(execution_id) is not None:
        return runner._execution_control
    from .. import default_control_service

    return default_control_service()


def prepare_shutdown(runner) -> None:
    """Request cooperative pause before the worker's bounded process teardown."""
    from openprogram.runtime import maintenance

    runner._restart_shutdown = True
    shutdown_event = getattr(runner, "_shutdown_event", None)
    if shutdown_event is not None:
        shutdown_event.set()
        runner._dispatch_wake.set()
    seconds = window_seconds()
    if seconds == 0 or maintenance.blocks("worker_restart"):
        return
    store = runner._execution_store
    for execution in store.list_nonterminal():
        # A turn another process owns is not stopping with this one, and what
        # this process holds for it may be long out of date.
        if (
            execution.status is not ExecutionStatus.RUNNING
            or not execution.capabilities.pause
            or owned_by_another_process(execution.owner_lease)
        ):
            continue
        command_id = f"{_SHUTDOWN_PAUSE}{execution.current_attempt_id}"
        # A normal safe point can advance the version before pause acceptance.
        # Retrying never transfers shutdown ownership to a replacement attempt.
        for retry in range(3):
            try:
                with store._transaction() as connection:
                    current = store._require_execution(
                        connection, execution.execution_id
                    )
                    if (
                        current.status is not ExecutionStatus.RUNNING
                        or current.current_attempt_id != execution.current_attempt_id
                    ):
                        break
                    if not any(
                        e.kind == _REQUEST
                        and e.payload.get("pause_command_id") == command_id
                        for e in store.list_events(execution.execution_id)
                    ):
                        record_intent(
                            store,
                            connection,
                            current,
                            interrupted_at=time(),
                            seconds=seconds,
                            pause_command_id=command_id,
                        )
                asyncio.run(
                    _service(runner, execution.execution_id).request_pause(
                        command_id=command_id,
                        execution_id=execution.execution_id,
                        expected_version=current.status_version,
                        actor={"surface": "worker-restart"},
                    )
                )
                break
            except Exception as exc:
                if getattr(exc, "code", None) == "stale_version" and retry < 2:
                    continue
                _log.exception(
                    "could not checkpoint execution %s during shutdown",
                    execution.execution_id,
                )
                break


def _request_of(store, execution_id) -> dict:
    payload = store.get_agent_turn_input(execution_id) or {}
    return payload.get("request") or {}


def _own_branch(store, execution) -> str | None:
    """The branch of a compared model's turn, which runs beside the turns on
    every other branch: only a turn on this one supersedes it."""
    request = _request_of(store, execution.execution_id)
    return request.get("branch_id") if request.get("compare") else None


def _on_another_branch(store, execution_id, branch_id: str) -> bool:
    """Whether a run, or the run that started it, names a branch other than ``branch_id``."""
    seen = set()
    while execution_id and execution_id not in seen:
        seen.add(execution_id)
        named = _request_of(store, execution_id).get("branch_id")
        if named:
            return named != branch_id
        execution = store.get_execution(execution_id)
        execution_id = execution.parent_execution_id if execution is not None else None
    return False


def _superseded(store, execution, interrupted_at) -> bool:
    """Whether the user began another turn of the conversation after ``interrupted_at``.

    Check-ins and scheduled runs sit beside the conversation, so one of those
    starting says nothing about the user having moved on; nor does the new
    turn a restart started for another run it interrupted.
    """
    if not execution.session_id:
        return False
    from contextlib import closing
    with closing(store._connect()) as connection:
        later = connection.rows(
            "executions", session_id=execution.session_id,
            where=lambda row: row["execution_id"] != execution.execution_id
            and (row["parent_execution_id"] or "") != execution.execution_id
            and row["created_at"] > interrupted_at,
        )
    branch_id = _own_branch(store, execution) if later else None
    return any(
        not _part_of_automatic_work(store, row["execution_id"])
        and not _request_of(store, row["execution_id"]).get("restart_resume")
        and not (branch_id and _on_another_branch(store, row["execution_id"], branch_id))
        for row in later
    )


def _children_run(store, execution) -> bool:
    """Whether what an interrupted turn started still runs. Its new turn waits for that to end."""
    from .chat_recovery import recovery_state

    return any(store.get_execution(child).current_attempt_id
               for child in recovery_state(store, execution)["active_children"])


def conversation_settling(store, session_id) -> bool:
    """A restart has still to decide whether an interrupted turn of this conversation goes on.

    Until then a message sent to the conversation supersedes that turn. Not
    counted: a turn that runs again, automatic work (a message does not
    supersede it), and an intent that a pass left open for something the
    restart does not decide, such as an effect the user has to reconcile.

    Reads what is in memory: a session with an open intent is loaded at start
    and stays, so no other conversation is read for this answer.
    """
    if not session_id:
        return False
    from contextlib import closing
    with closing(store._connect()) as connection:
        own = [row["execution_id"] for row in connection.rows("executions", session_id=session_id)]
        asked = {row["execution_id"] for row in connection.rows("execution_events", execution_id=own, kind=_REQUEST)}
    return any(undecided(store, store.get_execution(execution_id)) for execution_id in asked)


def recovery_to_come(store, session_id) -> bool:
    """Whether a turn of this conversation was cut off with its process and
    startup recovery has still to look at it. The port answers before that:
    the turn holds its branch no more, and nothing is written yet of the
    decision to come."""
    return any(_not_yet_recovered(store, turn) for turn in store.list_nonterminal(session_id=session_id))


def _not_yet_recovered(store, execution) -> bool:
    if execution.current_attempt_id is None and (
            execution.status is not ExecutionStatus.QUEUED or store.get_agent_turn_input(execution.execution_id) is None):
        return False
    lease = execution.owner_lease
    if "process_owner" not in lease or process_owner_may_be_alive(lease) or _part_of_automatic_work(
            store, execution.execution_id):
        return False
    now = monotonic()
    return now < _undecided_until.setdefault((execution.execution_id, None), now + _DECISION_SECS)


def undecided(store, execution) -> bool:
    """Whether a restart has still to decide if this interrupted run goes on."""
    if execution is None or execution.current_attempt_id:
        return False
    intents = _open_intents(store, execution)
    if not intents:
        return False
    event = intents[-1]
    if event.payload.get("mode") != "new_turn":
        if execution.status is not ExecutionStatus.PAUSED:
            return False
        command = store.get_command(_continue_command_id(execution, event))
        if command is not None and command.status is CommandStatus.APPLIED:
            return False  # Continued, and paused again since.
    if _part_of_automatic_work(store, execution.execution_id):
        return False
    now = monotonic()
    return now < _undecided_until.setdefault((execution.execution_id, event.sequence), now + _DECISION_SECS)


def _continue_command_id(execution, event) -> str:
    return f"worker-restart:continue:{execution.execution_id}:{event.sequence}"


def _left_open(execution, event, *, waits: bool) -> None:
    """A pass did not decide this intent: it waits for another run to end, or for the user."""
    _undecided_until[execution.execution_id, event.sequence] = monotonic() + _DECISION_SECS if waits else 0.0


def _announce_decided(store, session_ids) -> set:
    """Tell the clients of each conversation that settled; the ones still undecided."""
    from openprogram.runtime import interface_link

    from ..run_control.tokens import turn_ended

    undecided = set()
    for session_id in session_ids:
        try:
            if conversation_settling(store, session_id):
                undecided.add(session_id)
            else:
                turn_ended(session_id)  # turns nobody typed waited for the decision
                interface_link.run_state_changed(session_id)
        except Exception:  # noqa: BLE001 - a client that waits asks again itself
            _log.exception("could not report the restart's decision for %s", session_id)
    return undecided


def report_recovered(runner, session_ids) -> None:
    """Report the run state of conversations whose runs startup recovery found
    cut off. One a restart has still to decide is reported with the decision,
    also when the user or the time limit decides before the first pass."""
    runner._restart_undecided_sessions = _announce_decided(
        runner._execution_store, {session_id for session_id in session_ids if session_id})


def not_continued(store, execution) -> None:
    """Whoever waits on this cut-off turn hears that no restart will continue it."""
    try:
        from ..hooks import restart_abandoned
        restart_abandoned(store, execution)
    except Exception:  # noqa: BLE001 - the restart's own bookkeeping goes on
        _log.exception("could not report the end of %s", execution.execution_id)


def _settle(store, execution, event, outcome):
    with store._transaction() as connection:
        store._append_event(
            connection,
            execution_id=execution.execution_id,
            execution_version=execution.status_version,
            kind=_SETTLED,
            payload=dict(request_sequence=event.sequence, outcome=outcome),
            created_at=time(),
        )


def _is_scheduled_run(store, execution) -> bool:
    """A scheduled task's turn: on its own branch, beside the conversation."""
    payload = store.get_agent_turn_input(execution.execution_id) or {}
    return bool((payload.get("request") or {}).get("scheduled_task"))


def _speaker(store, execution_id) -> object:
    return _request_of(store, execution_id).get("speaker_id")


def _part_of_automatic_work(store, execution_id) -> bool:
    """A check-in or scheduled run, or something one of them started."""
    seen = set()
    while execution_id and execution_id not in seen:
        seen.add(execution_id)
        if _speaker(store, execution_id) in _AUTOMATIC_SPEAKERS:
            return True
        execution = store.get_execution(execution_id)
        execution_id = execution.parent_execution_id if execution is not None else None
    return False


def is_check_in(store, execution_id) -> bool:
    """An always-on check-in: cheap to repeat, so a restart never continues it."""
    return _speaker(store, execution_id) == _CHECK_IN_SPEAKER


def _ancestors(store, execution) -> list:
    """The runs above this one, nearest first.

    A Retry or Create branch starts from a saved point of its source and is a
    run of its own, so the chain stops at the branch.
    """
    found = []
    seen = {execution.execution_id}
    current = execution
    while (current.parent_execution_id and not current.source_checkpoint_id
           and current.parent_execution_id not in seen):
        seen.add(current.parent_execution_id)
        current = store.get_execution(current.parent_execution_id)
        if current is None:
            break
        found.append(current)
    return found


def _nobody_is_waiting_for(runner, execution) -> bool:
    """A child Job started for a caller that is gone, with no run above it left.

    Only a Job its caller waits on qualifies: one started in the background
    reports on its own when it finishes, and outlives its parent by design.
    """
    store = runner._execution_store
    if not execution.parent_execution_id or store.get_job_agent_input(execution.execution_id) is None:
        return False
    if any(ancestor.status not in TERMINAL_EXECUTION_STATUSES for ancestor in _ancestors(store, execution)):
        return False
    job = runner.get_job(execution.execution_id)
    return job is not None and job.wait


def _nobody_can_continue(runner, execution) -> bool:
    """A turn no user can reach to continue by hand, or whose result nobody would read."""
    store = runner._execution_store
    return (_is_scheduled_run(store, execution) or is_check_in(store, execution.execution_id)
            or _nobody_is_waiting_for(runner, execution))


def _give_up(runner, execution, event, outcome):
    """No restart will continue this turn.

    A chat's turn stays paused for the user to continue by hand. No one can
    reach a scheduled run's or a check-in's, and a waited-on child's caller is
    gone, so these end here; for a scheduled run that ending is what tells the
    task page and the user.
    """
    store = runner._execution_store
    not_continued(store, execution)
    # Before the transaction: a Job's record sits behind the session lock, and
    # admission takes that lock before this store's own.
    ends_here = execution.status is ExecutionStatus.PAUSED and _nobody_can_continue(runner, execution)
    with store._ending_transaction(execution.execution_id) as connection:
        store._append_event(
            connection,
            execution_id=execution.execution_id,
            execution_version=execution.status_version,
            kind=_SETTLED,
            payload=dict(request_sequence=event.sequence, outcome=outcome),
            created_at=time(),
        )
        if ends_here:
            store._transition_execution(
                connection, execution.execution_id, expected_version=execution.status_version,
                target=ExecutionStatus.INTERRUPTED, reason_code=RESTART_NOT_CONTINUED,
            )


def _fallback_after_contract_mismatch(store, execution, event, command):
    """A rejected immutable checkpoint can request a fresh chat, never tool replay."""
    payload = store.get_agent_turn_input(execution.execution_id)
    if (not payload or payload.get("kind") != "chat"
            or payload.get("request", {}).get("source") not in {"web", "tui", "acp"}):
        return False
    with store._transaction() as connection:
        if connection.exists(
            "execution_events", execution_id=execution.execution_id, kind=_SETTLED,
            where=lambda row: _request_sequence(row) == event.sequence,
        ):
            return True
        current = store._require_execution(connection, execution.execution_id)
        if (current.status is not ExecutionStatus.PAUSED or current.current_attempt_id
                or current.reason_code != "continuation_contract_mismatch"
                or current.status_version != command.result_version):
            return False
        store._append_event(connection, execution_id=current.execution_id,
            execution_version=current.status_version, kind=_REQUEST,
            payload=dict(event.payload, mode="new_turn", expected_version=current.status_version,
                         pause_command_id=None), created_at=time())
        store._append_event(connection, execution_id=current.execution_id,
            execution_version=current.status_version, kind=_SETTLED,
            payload=dict(request_sequence=event.sequence, outcome="checkpoint_incompatible"), created_at=time())
    return True


def stopped_by_a_restart(store, execution) -> bool:
    return execution.reason_code in _PAUSED_BY_RESTART or any(
        command.command_id.startswith(_SHUTDOWN_PAUSE)
        and command.status is CommandStatus.APPLIED
        and command.result_version == execution.status_version
        for command in store.list_commands(execution.execution_id)
    )


def _open_intents(store, execution) -> list:
    events = store.list_events(execution.execution_id)
    settled = {e.payload.get("request_sequence") for e in events if e.kind == _SETTLED}
    return [e for e in events if e.kind == _REQUEST and e.sequence not in settled]


def _has_open_intent(store, execution) -> bool:
    return bool(_open_intents(store, execution))


def new_turn_undecided(store, execution) -> bool:
    """Whether a restart has still to decide if a new turn continues this interrupted one."""
    return (execution.status is ExecutionStatus.INTERRUPTED
            and any(e.payload.get("mode") == "new_turn" for e in _open_intents(store, execution)))


def _end_stranded_runs(runner) -> None:
    """End what an earlier restart paused and no intent will ever pick up.

    Before intents reached the log, each restart forgot its own. A chat stays
    paused for the user; nobody can reach these.
    """
    store = runner._execution_store
    ended = 0
    for execution in store.list_nonterminal():
        try:
            if (execution.status is not ExecutionStatus.PAUSED or execution.current_attempt_id
                    or not _nobody_can_continue(runner, execution)
                    or not stopped_by_a_restart(store, execution)
                    or _has_open_intent(store, execution)):
                continue
            with store._ending_transaction(execution.execution_id) as connection:
                store._transition_execution(
                    connection, execution.execution_id, expected_version=execution.status_version,
                    target=ExecutionStatus.INTERRUPTED, reason_code=RESTART_NOT_CONTINUED,
                )
            ended += 1
        except Exception:  # noqa: BLE001 - one run must not keep the others stranded
            _log.exception("could not end stranded run %s", execution.execution_id)
    if ended:
        _log.info("ended %d run(s) an earlier restart left paused", ended)


def reconcile(runner) -> None:
    """Resume the exact restart-owned pause, honoring any explicit deadline."""
    from openprogram.runtime import maintenance

    if getattr(runner, "_restart_shutdown", False) or maintenance.blocks(
        "worker_restart"
    ):
        return
    store = runner._execution_store
    if not getattr(runner, "_stranded_runs_ended", False):
        runner._stranded_runs_ended = True
        _end_stranded_runs(runner)
    from contextlib import closing
    with closing(store._connect()) as connection:
        # Include interrupted frames until their durable new-turn request settles.
        settled = {
            (row["execution_id"], _request_sequence(row))
            for row in connection.rows("execution_events", kind=_SETTLED)
        }
        open_intents = [
            (row["execution_id"], row["sequence"])
            for row in connection.rows("execution_events", kind=_REQUEST, order="sequence")
            if (row["execution_id"], row["sequence"]) not in settled
        ]
    for key in set(_undecided_until) - set(open_intents):
        if key[1] is not None:  # the limit of a turn that was not recovered yet stays
            _undecided_until.pop(key, None)
    ids = list(dict.fromkeys(execution_id for execution_id, _sequence in open_intents))
    # A session stays here from the pass that first saw it undecided to the
    # one that finds it decided, whoever decided it in between.
    waiting = set(getattr(runner, "_restart_undecided_sessions", ()))
    for execution_id in ids:
        execution = store.get_execution(execution_id)
        if undecided(store, execution):
            waiting.add(execution.session_id)
    try:
        _decide(runner, store, ids)
    finally:
        runner._restart_undecided_sessions = _announce_decided(store, waiting)


def _decide(runner, store, ids) -> None:
    for execution_id in ids:
        execution = store.get_execution(execution_id)
        if (
            execution is None or execution.current_attempt_id
        ):
            continue
        events = store.list_events(execution.execution_id)
        requests = [e for e in events if e.kind == _REQUEST]
        if not requests:
            continue
        event = requests[-1]
        answered = {e.payload.get("request_sequence") for e in events if e.kind == _SETTLED}
        # A shutdown that died before its pause took hold left an intent the
        # next Worker's recovery wrote over.
        for replaced in requests[:-1]:
            if replaced.sequence not in answered:
                _settle(store, execution, replaced, "replaced")
        if event.sequence in answered:
            continue
        data = event.payload
        # A check-in is cheap to repeat: a stale one must neither go on acting
        # nor start over, and it is admitted as a web turn, so a new-turn
        # intent reaches it too.
        if (data.get("mode") == "new_turn" or execution.status is ExecutionStatus.PAUSED) and is_check_in(
            store, execution.execution_id
        ):
            _give_up(runner, execution, event, "check_in_not_resumed")
            continue
        if data.get("mode") == "new_turn":
            from ..hooks import start_recovery_turn
            try:
                outcome = start_recovery_turn(store, execution, event)
                if outcome:
                    if outcome != "new_turn_admitted":
                        not_continued(store, store.get_execution(execution.execution_id))
                    _settle(store, store.get_execution(execution.execution_id), event, outcome)
                else:
                    _left_open(execution, event, waits=_children_run(store, execution))
            except Exception:
                _log.exception("new-turn recovery failed for %s", execution.execution_id)
            continue
        if execution.status in TERMINAL_EXECUTION_STATUSES:
            _settle(store, execution, event, "execution_ended")
            continue
        if execution.status is not ExecutionStatus.PAUSED:
            continue
        command_id = _continue_command_id(execution, event)
        existing = store.get_command(command_id)
        if existing is not None:
            if (existing.status is CommandStatus.REJECTED
                    and existing.rejection_code == "continuation_contract_mismatch"
                    and _fallback_after_contract_mismatch(store, execution, event, existing)):
                continue
            if existing.status is CommandStatus.REJECTED:
                _give_up(runner, execution, event, existing.status.value)
            elif existing.status is CommandStatus.APPLIED:
                _settle(store, execution, event, existing.status.value)
            continue
        if _nobody_is_waiting_for(runner, execution):
            _give_up(runner, execution, event, "nobody_waiting")
            continue
        pause_id = data["pause_command_id"]
        pause = store.get_command(pause_id) if pause_id else None
        expected = (
            pause.result_version
            if pause is not None and pause.status is CommandStatus.APPLIED
            else data["expected_version"]
            if pause_id is None
            else None
        )
        if expected != execution.status_version:
            _give_up(runner, execution, event, "execution_changed")
            continue
        if (
            time() < data["interrupted_at"]
            or (data["resume_before"] is not None and time() > data["resume_before"])
            or window_seconds() == 0
        ):
            _give_up(runner, execution, event, "expired")
            continue
        # The user has moved on: a later turn of this conversation started
        # after the interruption, so continuing this one now would act out
        # of turn. It stays paused for the user to continue by hand. A
        # scheduled run is on its own branch and cannot be out of turn.
        if not _is_scheduled_run(store, execution) and _superseded(store, execution, data["interrupted_at"]):
            not_continued(store, execution)
            _settle(store, execution, event, "superseded")
            continue
        service = _service(runner, execution.execution_id)
        if service.effects.list_unresolved(execution.execution_id):
            _left_open(execution, event, waits=False)
            continue
        try:
            kwargs = dict(
                command_id=command_id,
                execution_id=execution.execution_id,
                expected_version=execution.status_version,
                actor={"surface": "worker-restart"},
            )
            if store.get_job_agent_input(execution.execution_id) is not None:
                runner.queue_job_resume(**kwargs, step=False)
            else:
                asyncio.run(service.request_continue(**kwargs))
        except BranchBusy:
            _left_open(execution, event, waits=True)  # the next pass tries again
        except Exception:
            _log.exception("automatic restart failed for %s", execution.execution_id)
