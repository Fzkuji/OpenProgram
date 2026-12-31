"""Who has a branch of a conversation.

A turn holds the branch it writes on, and nobody else starts there until it
gives the branch up. Both facts are read from what is stored: the request a
turn was admitted with names its branch (:func:`branch_of`), and its row says
whether it runs or waits (:func:`holds`). No attempt is created for a turn
while something is :func:`in_the_way` of it.

What the store does not show is a :class:`Claim`, an object in memory: a
request being prepared, /compact, a rewind, a branch operation, and the last
work of a turn that has ended. :func:`take` is the only function that gives
one out, and its owner releases it in a ``finally``.

Every question about a branch is answered by :func:`holder`, for every kind of
turn: a new kind needs no entry in a list. A turn paused by the person, or cut
off with no process left, holds nothing: the conversation goes on without it.
"""
from __future__ import annotations

import logging
import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from typing import Any, Protocol

from openprogram.state.store.session.operations import OPERATION_KINDS

from .model import ExecutionRecord, ExecutionStatus

_log = logging.getLogger(__name__)

#: Pauses that keep the branch: the person answers the question or approval
#: and the same execution goes on.
WAITING_PAUSE_REASONS = frozenset({"wait_open", "system_access_required"})

#: What is done on a branch. ``queued``: a turn is next in line, so nobody
#: else is given the branch, but it keeps no other turn from ending there.
#: ``ending``: a turn is being stopped, or has ended and does its last work.
QUEUED, RUNNING, WAITING, ENDING = "queued", "running", "waiting", "ending"

#: How long the end of a turn is waited for. The last work of an ended turn
#: takes about a tenth of a second; past this it holds the branch no more.
ENDING_SECONDS = 5.0
#: How often a wait looks again for what other processes ended.
_RESYNC_SECONDS = 2.0


@dataclass(eq=False)
class Claim:
    """A branch given to work the store does not show. One owner releases it.

    Before its turn is admitted it stands for the work itself. From
    :meth:`bind` on the turn's row says whether it runs, and the claim adds
    what the clients call it, until the last work of the turn is done.
    """

    session_id: str
    branch_id: str = ""
    #: The message or operation id the clients know the work by.
    owner: str = ""
    kind: str = "reply"
    #: ``conversation``: a rewind that changes files; it holds every branch.
    scope: str = "branch"
    #: The request's own key, so that its repeat is recognised.
    key: str | None = None
    label: str = "_chat"
    execution_id: str | None = None
    op_id: str = field(default_factory=lambda: "op_" + uuid.uuid4().hex)
    #: Raised by a stop, as a turn's ``status_version`` is.
    version: int = 1
    started_at: float = field(default_factory=time.time)
    #: Set by a stop; work without an execution looks at it.
    stop: threading.Event = field(default_factory=threading.Event)
    #: The other worker that gave it out; ``None``: this process.
    worker_id: str | None = None
    _recorded: bool = False
    _ended_at: float | None = None

    @property
    def given(self) -> bool:
        with _lock:
            return self.op_id in _claims

    def bind(self, execution_id: str) -> None:
        """Its turn is admitted: the claim moves to the branch that turn writes on."""
        from openprogram.runtime.execution import default_store

        store = default_store()
        execution = store.get_execution(execution_id)
        branch_id = branch_of(store, execution) if execution is not None else None
        if not self.owner:
            source = store.get_execution_input(execution_id)
            self.owner = (source.user_message_id if source is not None else None) or ""
        with _lock:
            left = self.branch_id if self.op_id in _claims else None
            self.execution_id = execution_id
            self.branch_id = self.branch_id if branch_id is None else branch_id
            _claims[self.op_id] = self
        self._forget_record()  # the turn's row says it to other processes
        if _host is not None:
            _host.moved(self, left)

    def tell(self) -> None:
        """Have the clients told who has the branch now."""
        if _host is not None:
            _host.told(self, released=False)

    def release(self) -> None:
        """Give the branch up. A second release does nothing."""
        from .run_control.tokens import turn_ended

        with _lock:
            if _claims.pop(self.op_id, None) is None:
                return
        self._forget_record()
        if _host is not None:
            _host.dropped(self)
            _host.told(self, released=True)
        turn_ended(self.session_id)

    def _forget_record(self) -> None:
        from openprogram.state.store.session.operations import finish_operation

        if not self._recorded:
            return
        self._recorded = False
        try:
            finish_operation(self.session_id, self.op_id)
        except Exception:
            # The record of a process that ended counts as cancelled.
            _log.debug("operation record of %s not removed", self.session_id, exc_info=True)

    def _state(self) -> str | None:
        """Its state when no row of a turn stands for it."""
        if self.execution_id is None or self.worker_id is not None:
            return RUNNING
        now = time.monotonic()
        if self._ended_at is None:
            self._ended_at = now
        return ENDING if now - self._ended_at < ENDING_SECONDS else None


class ClaimHost(Protocol):
    """The server of this process: it shows claims to clients and shares them with other workers."""

    def acquire(self, claim: Claim) -> bool: ...  # False: another worker has the branch, or the conversation is being deleted

    def moved(self, claim: Claim, left: str | None) -> None: ...

    def dropped(self, claim: Claim) -> None: ...

    def elsewhere(self, session_id: str | None) -> list[Claim]: ...

    def told(self, claim: Claim, *, released: bool) -> None: ...


_lock = threading.Lock()
_claims: dict[str, Claim] = {}
_host: ClaimHost | None = None


def register_host(host: ClaimHost | None) -> None:
    """Make ``host`` the server of this process (``None`` drops it)."""
    global _host
    _host = host


def claims(session_id: str | None = None) -> list[Claim]:
    """The claims of this process and of the workers it shares them with."""
    with _lock:
        found = [claim for claim in _claims.values() if session_id is None or claim.session_id == session_id]
    return found + (_host.elsewhere(session_id) if _host is not None else [])


@dataclass(frozen=True)
class Holder:
    """Who has a branch: a turn (``execution``), or work only its ``claim`` stands for."""

    branch_id: str
    state: str
    execution: ExecutionRecord | None = None
    claim: Claim | None = None

    @property
    def session_id(self) -> str:
        return (self.execution or self.claim).session_id

    @property
    def execution_id(self) -> str | None:
        return (self.execution or self.claim).execution_id

    @property
    def elsewhere(self) -> bool:
        """Whether another process has the branch. That it gives the branch up is not signalled in this one."""
        from .process_owner import owned_by_another_process

        return owned_by_another_process(self.execution.owner_lease) if self.execution else not self.claim.given

    def has(self, branch_id: str) -> bool:
        return self.branch_id == branch_id or (self.claim is not None and self.claim.scope == "conversation")

    def __str__(self) -> str:
        if self.execution_id:
            return f"execution {self.execution_id}"
        return f"{self.claim.kind} {self.claim.owner or self.claim.op_id}"


def stored_request(store: Any, execution_id: str) -> dict:
    """What an execution was admitted with: a chat turn's or a Job's request, a
    function run's whole input; ``{}`` for any other."""
    payload = store.get_agent_turn_input(execution_id)
    if payload is None:
        return (store.get_job_agent_input(execution_id) or {}).get("turn_request") or {}
    return payload.get("request") or {} if payload["kind"] == "chat" else payload


def _selected(session_id: str) -> str:
    """The selected branch; ``""`` for a conversation with no branch recorded yet."""
    from openprogram.runtime.context.session_database import default_db
    return (default_db().get_session(session_id) or {}).get("active_branch_id") or ""


def _on(session_id: str, named: str | None) -> str:
    """The branch ``named`` means: none is the selected one. A conversation
    with no branch recorded has one line, whatever its turns call it."""
    selected = _selected(session_id)
    return (named or selected) if selected else selected


def _writes_on_branch(request: dict, session_id: str) -> bool:
    if request.get("scheduled_task"):
        return True  # on the task's own branch
    if request.get("background"):
        return False
    if request.get("advance_head", True) or request.get("side_branch"):
        return True
    # A message from an agent of another conversation extends the branch it is
    # sent to, selected or not. A helper of this one writes on a branch of its
    # own, which has no record: its ``branch_id`` is its caller's.
    return (request.get("message_origin") == "agent_delivery"
            and request.get("spawned_from_session") != session_id)


def _branch_of_call(store: Any, execution: ExecutionRecord) -> str | None:
    """A function run stores no branch: it is on the one that holds its call."""
    from openprogram.runtime.context.session_database import default_db
    source = store.get_execution_input(execution.execution_id)
    call_id = source.assistant_message_id if source is not None else None
    return default_db().branch_holding(execution.session_id, call_id) if call_id else None


def branch_of(store: Any, execution: ExecutionRecord) -> str | None:
    """The branch a turn writes on; ``None`` when it runs beside the conversation
    (a check-in, a helper, a step of another run, an App call, a workflow)."""
    session_id = execution.session_id
    request = stored_request(store, execution.execution_id)
    if not request or (execution.parent_execution_id and store.get_job_agent_input(execution.execution_id) is None):
        return None
    if request.get("kind") == "forced_tool":
        named = _branch_of_call(store, execution)
    elif _writes_on_branch(request, session_id):
        named = request.get("branch_id")
    else:
        return None
    return _on(session_id, named)


def _process_may_be_alive(execution: ExecutionRecord) -> bool:
    from .process_owner import process_owner_may_be_alive
    lease = execution.owner_lease
    return "process_owner" not in lease or process_owner_may_be_alive(lease)


def holds(execution: ExecutionRecord) -> bool:
    """Whether a turn runs, or waits for an answer it goes on with. Every pause
    and every ending clears the attempt in the same commit."""
    if execution.current_attempt_id is None:
        return execution.status is ExecutionStatus.PAUSED and execution.reason_code in WAITING_PAUSE_REASONS
    return _process_may_be_alive(execution)


def _in_line(store: Any, execution: ExecutionRecord) -> bool:
    """Whether a turn is about to start: a chat turn whose process is there, or
    a Job handed to the dispatcher. One still in an inbox has no place yet."""
    if execution.status is not ExecutionStatus.QUEUED or execution.current_attempt_id is not None:
        return False
    if store.get_job_agent_input(execution.execution_id) is not None:
        return store.job_to_start(execution.execution_id)
    return _process_may_be_alive(execution)


def place_of(store: Any, execution: ExecutionRecord) -> Holder | None:
    """What a turn has of its branch now: it holds it, is next in line, or nothing."""
    if execution.status is ExecutionStatus.CANCELLING and holds(execution):
        state = ENDING
    elif holds(execution):
        state = RUNNING if execution.current_attempt_id is not None else WAITING
    elif _in_line(store, execution):
        state = QUEUED
    else:
        return None
    branch_id = branch_of(store, execution)
    return None if branch_id is None else Holder(branch_id, state, execution)


def _operations_elsewhere(session_id: str) -> list[Claim]:
    """The operations other processes of this computer recorded."""
    from openprogram.state.store.catalog.catalog import this_process
    from openprogram.state.store.session.operations import running_operations

    return [
        Claim(session_id, op.get("branch_id") or "", kind=op["kind"], scope=op.get("scope") or "branch",
              op_id=op["op_id"], started_at=op.get("started_at") or 0.0)
        for op in running_operations(session_id) if op.get("process") != this_process()
    ]


def holders(store: Any, session_id: str | None = None) -> list[Holder]:
    """Everyone who has a branch, those that hold it before those in line."""
    given = claims(session_id)
    if session_id is not None:
        store.tables.ensure_session(session_id)  # with what other processes began
        given += _operations_elsewhere(session_id)
    bound = {claim.execution_id: claim for claim in given if claim.execution_id}
    places = []
    for execution in store.list_nonterminal(session_id=session_id):
        place = place_of(store, execution)
        if place is not None:
            claim = bound.pop(execution.execution_id, None)
            if claim is not None:
                claim._ended_at = None
            places.append(replace(place, claim=claim))
    for claim in given:
        if claim.execution_id is None or claim.execution_id in bound:
            state = claim._state()
            if state is not None:
                places.append(Holder(_on(claim.session_id, claim.branch_id), state, claim=claim))
    return sorted(places, key=lambda place: place.state == QUEUED)


def holder(store: Any, session_id: str, branch_id: str | None = None, *, besides: str | None = None) -> Holder | None:
    """Who has ``branch_id`` (``None``: the branch selected now), or nobody.
    ``besides`` leaves out the claim with that ``owner``: the asker's own."""
    wanted = _on(session_id, branch_id)
    return next((place for place in holders(store, session_id) if place.has(wanted)
                 and not (besides and place.claim is not None and place.claim.owner == besides)), None)


def in_the_way(store: Any, execution: ExecutionRecord) -> Holder | None:
    """What keeps ``execution`` from starting now: something else holds the
    branch it writes on.

    Nothing is in the way of a turn that has its branch already (an answered
    question goes on), nor of one started inside the turn that has it (a
    /merge starts a turn of its own and waits for it).
    """
    from .run_control import get_current_execution_id

    branch_id = None if holds(execution) else branch_of(store, execution)
    if branch_id is None:
        return None
    own = {execution.execution_id, get_current_execution_id()}
    return next((place for place in holders(store, execution.session_id)
                 if place.state != QUEUED and place.has(branch_id)
                 and (place.execution_id is None or place.execution_id not in own)), None)


def taken(store: Any, session_id: str, branch_id: str | None = None) -> bool:
    """Whether a turn that nobody typed has to wait for the branch: somebody
    has it, a message of a person is next there, or a restart has still to
    decide whether a turn of the conversation goes on, which a new turn would
    supersede."""
    from openprogram.state.store.session import waiting_messages

    from .recovery.restart import conversation_settling
    return (holder(store, session_id, branch_id) is not None or waiting_messages.in_line(session_id, branch_id)
            or conversation_settling(store, session_id))


class BranchTaken(RuntimeError):
    """The branch was not given out: ``holder`` has it. ``None``: the wait was
    given up, another worker was faster, or the conversation is being deleted."""

    def __init__(self, session_id: str, holder: Holder | None = None) -> None:
        self.holder = holder
        #: What ``host.language.said`` shows a Chinese reader.
        self.zh = f"对话 {session_id} 的分支正由{holder or '其他工作'}占用；请等它结束，或先停止它"
        super().__init__(f"{holder or 'other work'} has the branch in session {session_id}; "
                         "wait for it to end or stop it first")


def take(session_id: str, branch_id: str | None = None, *, wait: float = 0.0, at_once: bool = False,
         repeat_wait: float = 0.0, give_up: Callable[[], bool] | None = None, **work: Any) -> Claim:
    """Give out the branch (``None``: the selected one) for ``work`` (``owner``,
    ``kind``, ``scope``, ``key`` and ``label`` of its :class:`Claim`).

    It raises :class:`BranchTaken` when somebody else has the branch still
    after ``wait`` seconds. A turn that is ending is waited for all the same,
    for up to ``ENDING_SECONDS``, and work with the same ``key`` for
    ``repeat_wait``. ``give_up`` ends the wait early.

    Who has the branch is read under the conversation's lock. When that lock
    is not had in time, ``SessionLockTimeout`` says so: nobody was found to
    have the branch. ``at_once`` waits for nothing, neither the lock nor an
    ending turn, for a caller that looks again later.
    """
    from openprogram.host._platform import changes
    from openprogram.state.store.session.files import session_lock

    from .run_control.tokens import TURN_ENDED_TOPIC

    claim = Claim(session_id, **work)
    if claim.kind not in OPERATION_KINDS:
        raise ValueError(f"unknown operation kind {claim.kind!r}")
    asked = time.monotonic()
    wake = threading.Event()
    waits_for = None
    unsubscribes = (
        changes.subscribe(TURN_ENDED_TOPIC, lambda _keys: wake.set()),
        changes.subscribe("run_tables", lambda tables: wake.set() if "executions" in tables else None),
    )
    try:
        while True:
            wake.clear()
            if give_up is not None and give_up():
                raise BranchTaken(session_id)
            left = asked + wait - time.monotonic()
            lock_wait = 0.0 if at_once else min(session_lock.DEFAULT_WAIT, left) if left > 0 else session_lock.DEFAULT_WAIT
            try:
                with session_lock.session_interprocess_lock(session_id, timeout=lock_wait):
                    other = _give(claim, branch_id)
            except session_lock.SessionLockTimeout:
                if time.monotonic() >= asked + wait:
                    raise
                continue
            if other is None:
                if give_up is not None and give_up():
                    claim.release()
                    raise BranchTaken(session_id)
                return claim
            until = wait
            if other.state == ENDING:
                until = max(until, ENDING_SECONDS)
            if claim.key and other.claim is not None and other.claim.key == claim.key:
                until = repeat_wait
            left = asked + until - time.monotonic()
            if at_once or left <= 0:
                raise BranchTaken(session_id, other)
            if str(other) != waits_for:
                waits_for = str(other)
                _log.info("%s waits in session %s: %s has the branch", claim.kind, session_id, waits_for)
            wake.wait(min(left, _RESYNC_SECONDS))
    finally:
        for unsubscribe in unsubscribes:
            unsubscribe()


def _give(claim: Claim, branch_id: str | None) -> Holder | None:
    """Give ``claim`` its branch, or say who has it; the caller holds the conversation's lock."""
    from openprogram.runtime.execution import default_store
    from openprogram.state.store.session.operations import record_operation

    from .run_control.tokens import turn_ended

    claim.branch_id = _on(claim.session_id, branch_id)
    store = default_store()
    # Every attempt is created under this lock, that of a Continue without the
    # conversation's: the branch is asked for and given in one step.
    with store.tables.lock:
        other = next((place for place in holders(store, claim.session_id) if place.has(claim.branch_id)), None)
        if other is not None:
            return other
        with _lock:
            _claims[claim.op_id] = claim
    if _host is not None and not _host.acquire(claim):
        with _lock:
            del _claims[claim.op_id]
        turn_ended(claim.session_id)  # who found it meanwhile looks again
        raise BranchTaken(claim.session_id)
    if claim.kind == "reply":
        return None
    try:
        # Other processes see it, and a restart finds it cancelled.
        record_operation(claim.session_id, {
            "op_id": claim.op_id, "kind": claim.kind, "branch_id": claim.branch_id or None,
            "scope": claim.scope, "started_at": claim.started_at})
        claim._recorded = True
    except Exception as exc:
        if claim.scope == "conversation":
            claim.release()  # without its record it would not hold other processes back
            raise TimeoutError("operation record not written") from exc
        _log.debug("operation record not written for %s", claim.session_id, exc_info=True)
    return None


__all__ = [
    "BranchTaken", "Claim", "ClaimHost", "ENDING", "ENDING_SECONDS", "Holder", "QUEUED", "RUNNING", "WAITING",
    "WAITING_PAUSE_REASONS", "branch_of", "claims", "holder", "holders", "holds", "in_the_way", "place_of",
    "register_host", "stored_request", "take", "taken",
]
