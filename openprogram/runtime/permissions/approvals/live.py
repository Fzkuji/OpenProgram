"""An approval asked while a live process keeps running.

The tool-call gate suspends the execution at a safe point and resumes it
with the answer. An outside agent (Codex, Claude Code, an ACP agent) is a
running process that waits for its own answer, so its approvals are live
waits instead: opened on the running attempt, shown as the same
``question.asked`` card (the web and channel relays draw it like any
other), and answered through ``execution.wait.answer`` while the turn
blocks here.
"""
from __future__ import annotations

import logging
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, Callable, Iterator, Mapping, Optional, Sequence

_log = logging.getLogger(__name__)

#: How often the waiting turn reads the wait's state.
_POLL_SECONDS = 0.2

#: How often a waiting approval card reads the permission mode chosen now.
_MODE_CHECK_SECONDS = 1.0

#: Only the caller that atomically withdrew the card can act on a change of mode.
_RETRACTED = object()


@dataclass(frozen=True)
class LiveOwner:
    """The running attempt an approval belongs to."""

    session_id: str
    execution_id: str
    attempt_id: str
    generation: int
    producer_id: str
    #: The execution store the attempt lives in (the default one when None).
    store: Any = None


@dataclass(frozen=True)
class LiveDecision:
    """``allow`` (with the scope picked), ``deny`` (with what the person said about it), or
    ``cancelled`` (Stop or timeout)."""

    outcome: str
    scope: str = "once"
    note: str = ""

    @property
    def allowed(self) -> bool:
        return self.outcome == "allow"


def ask_live_approval(
    owner: LiveOwner,
    *,
    tool: str,
    arguments: Mapping[str, Any],
    reason: str = "",
    write_root: str = "",
    view_of: str = "",
    kept_rules: Sequence[str] = (),
    allowed_scopes: Sequence[str] = ("once", "session"),
    judged: Optional[tuple[str, Mapping[str, Any]]] = None,
    publish: Callable[[dict], None],
    cancel_event: Optional[threading.Event] = None,
    timeout: Optional[float] = None,
    ended: Optional[Callable[[], bool]] = None,
    allowed_now: Optional[Callable[[], bool]] = None,
    call: Optional[tuple[str, str]] = None,
) -> LiveDecision:
    """Open an approval wait, show it, and block until it is settled.

    ``judged`` is the call as OpenProgram names it, whose danger the card
    shows, when an outside agent has other names for it.

    ``allowed_now`` says the permission mode chosen meanwhile allows the call
    (the person switched to Bypass with the card open): the card is taken
    back and the answer is ``allow``.

    ``publish`` sends the ``question.asked`` frame (the turn's event sink);
    the bus also gets the event, so a channel bound to the conversation
    relays it. A Stop (``cancel_event``) closes the wait and returns
    ``cancelled``. ``reason`` is why the agent asks, in its own words, ``write_root``
    a folder an allowance for the session also opens for writing, ``view_of`` the
    MCP server whose view asks, and ``kept_rules`` what a longer yes is kept as: the
    card says each (``card_text``). ``ended`` says the request is gone (the agent stopped, or
    withdrew it): the card is taken back and the wait ends ``cancelled``.
    ``call`` is the call the agent asks about, by the id of its reply and its
    own id there: it is recorded as waiting while the wait is open.
    """
    from openprogram.runtime.execution.waits import WaitStatus
    from openprogram.runtime.permissions.auto_mode.risk_tier import card_level

    scopes = [scope for scope in allowed_scopes if scope in ("once", "session", "always")] or ["once"]
    request = {
        "allow_custom": False,
        "tool": tool, "args": dict(arguments), "risk_level": card_level(*(judged or (tool, arguments))),
        "allowed_scopes": scopes,
        **{key: value for key, value in (("reason", reason), ("write_root", write_root), ("view_of", view_of),
                                         ("kept_rules", list(kept_rules))) if value},
    }
    granted: list[bool] = []
    checked_at = [time.monotonic()]

    def gone() -> bool:
        if ended is not None and ended():
            return True
        if allowed_now is not None and time.monotonic() - checked_at[0] >= _MODE_CHECK_SECONDS:
            checked_at[0] = time.monotonic()
            try:
                if allowed_now():
                    granted.append(True)
                    return True
            except Exception:  # noqa: BLE001 - the card stays for the person
                _log.debug("live approval mode check failed", exc_info=True)
        return False

    status, answer = _live_wait(owner, "approval", request, {"allowed_scopes": scopes},
                                publish=publish, cancel_event=cancel_event, timeout=timeout,
                                ended=gone if (ended is not None or allowed_now is not None) else None, call=call)
    if granted and status is WaitStatus.CANCELLED and answer is _RETRACTED:
        return LiveDecision("allow", "once")
    if status is WaitStatus.RESOLVED:
        answer = answer if isinstance(answer, Mapping) else {}
        return LiveDecision("allow", str(answer.get("scope") or "once"))
    if status is WaitStatus.DECLINED:
        return LiveDecision("deny", note=answer.strip() if isinstance(answer, str) else "")
    return LiveDecision("cancelled")


@contextmanager
def _call_waits(owner: LiveOwner, call: Optional[tuple[str, str]], kind: str) -> Iterator[Callable[[], None]]:
    """The call an outside agent asks about waits while this is open. It runs from then on if the
    function given here was called, and has not begun otherwise. One without a card, or that the
    agent did not name, has nothing to record, and one that ended with its reply meanwhile stays
    as it ended."""
    from openprogram.state.store.session.record_nodes import calls_named
    from openprogram.state.store.session.record_turns import start_call, suspend_call, withhold_call

    def record(step: Callable[[Any, int], None]) -> None:
        if call is None or not all(call):
            return
        from openprogram.runtime.context.session_database import default_db

        def write(w: Any) -> None:
            for n in calls_named(w, *call)[-1:]:
                if w.sql("SELECT 1 FROM node WHERE n=? AND ended IS NULL", (n,)).fetchone():
                    step(w, n)

        try:
            default_db().write_turn(owner.session_id, call[0], write)
        except Exception:  # noqa: BLE001 - the person is asked all the same
            _log.warning("the wait of call %s was not recorded", call[1], exc_info=True)

    begins = threading.Event()
    record(lambda w, n: suspend_call(w, n, kind))
    try:
        yield begins.set
    finally:
        record((lambda w, n: start_call(w, n, {})) if begins.is_set() else withhold_call)


@dataclass(frozen=True)
class LiveAnswer:
    """``answered`` (``value`` is one answer per question), ``declined`` (``value`` is what the
    person wrote instead, if anything), or ``cancelled`` (Stop or timeout)."""

    outcome: str
    value: Any = None


def ask_live_questions(
    owner: LiveOwner,
    questions: Sequence[Mapping[str, Any]],
    *,
    publish: Callable[[dict], None],
    cancel_event: Optional[threading.Event] = None,
    timeout: Optional[float] = None,
    ended: Optional[Callable[[], bool]] = None,
    call: Optional[tuple[str, str]] = None,
) -> LiveAnswer:
    """Ask the person an outside agent's questions (``runtime.ask``'s shape: prompt, options,
    multi, allow_custom) on the same card OpenProgram's own agent asks with, and block until
    they answer. ``call`` is as in :func:`ask_live_approval`."""
    from openprogram.runtime.execution.waits import WaitStatus

    request = {"prompt": "", "options": [], "multi": False, "allow_custom": False, "detail": "",
               "schema": {}, "questions": [dict(question) for question in questions]}
    status, answer = _live_wait(owner, "ask_many", request, {}, publish=publish,
                                cancel_event=cancel_event, timeout=timeout, ended=ended, call=call)
    if status is WaitStatus.RESOLVED:
        return LiveAnswer("answered", answer if isinstance(answer, list) else [])
    if status is WaitStatus.DECLINED:
        return LiveAnswer("declined", answer.strip() if isinstance(answer, str) else "")
    return LiveAnswer("cancelled")


def _live_wait(owner: LiveOwner, kind: str, request: dict, policy: dict, *,
               publish: Callable[[dict], None], cancel_event: Optional[threading.Event],
               timeout: Optional[float], ended: Optional[Callable[[], bool]] = None,
               wait_id: Optional[str] = None, call: Optional[tuple[str, str]] = None):
    """Open a live wait on the running attempt, show it, and block until it is settled:
    its final status and answer. A Stop (``cancel_event``) closes it. ``wait_id`` is the
    wait's id where the caller must know it before the card is shown.

    ``call`` begins when the answer is a yes, and when the request is gone without one
    (``ended``), as the agent then decides by itself."""
    with _call_waits(owner, call, kind) as let_begin:
        return _until_settled(owner, kind, request, policy, publish=publish, cancel_event=cancel_event,
                              timeout=timeout, ended=ended, wait_id=wait_id, let_begin=let_begin)


def _until_settled(owner: LiveOwner, kind: str, request: dict, policy: dict, *,
                   publish: Callable[[dict], None], cancel_event: Optional[threading.Event],
                   timeout: Optional[float], ended: Optional[Callable[[], bool]],
                   wait_id: Optional[str], let_begin: Callable[[], None]):
    from openprogram.runtime.execution import default_store
    from openprogram.runtime.execution.store.distributed_wait_bridge import get_distributed_wait_bridge
    from openprogram.runtime.execution.waits import (
        DurableWaitStore, WaitStatus, announce_question, question_frame_data,
    )

    store = owner.store if owner.store is not None else default_store()
    waits = DurableWaitStore(store)
    wait = waits.open_wait(
        execution_id=owner.execution_id, attempt_id=owner.attempt_id, generation=owner.generation,
        kind=kind, request=request,
        policy_snapshot={
            "version": 1, "kind": kind, "mode": "live", "producer_id": owner.producer_id,
            "on_answer": "continue", "on_decline": "continue", "on_timeout": "fail", **policy,
        },
        expires_at=0 if timeout is None else time.time() + timeout, wait_id=wait_id,
    )
    bridge = get_distributed_wait_bridge()
    settled_ev = bridge.register_wait_event(wait.wait_id)

    def close() -> bool:
        return wait.wait_id in waits.cancel_live_waits(
            execution_id=owner.execution_id, attempt_id=owner.attempt_id,
            generation=owner.generation, producer_id=owner.producer_id, wait_id=wait.wait_id,
        )

    try:
        execution = store.get_execution(owner.execution_id)
        data = question_frame_data(wait, session_id=owner.session_id,
                                  expected_version=execution.status_version if execution else 0)
        try:
            announce_question(data, publish)
        except Exception:  # noqa: BLE001 - the wait stays answerable from the recovery list
            _log.warning("live %s %s was not announced", kind, wait.wait_id, exc_info=True)

        last_kv_refresh = time.monotonic()
        while True:
            if cancel_event is not None and cancel_event.is_set():
                close()
                return WaitStatus.CANCELLED, None
            settled_ev.clear()
            store.tables.ensure_execution(wait.execution_id)    # another process may have answered it
            current = DurableWaitStore(store).get_wait(wait.wait_id)
            if current is None:
                return WaitStatus.CANCELLED, None
            if current.status in (WaitStatus.RESOLVED, WaitStatus.DECLINED, WaitStatus.EXPIRED, WaitStatus.CANCELLED):
                if current.status is WaitStatus.RESOLVED:
                    let_begin()
                return current.status, current.answer
            if 0 < current.expires_at <= time.time():
                waits.expire_due()
                continue
            if ended is not None and ended():
                # A decision, Stop or expiry may have committed during the mode check.
                # Read that outcome instead of replacing it with a local grant.
                if not close():
                    continue
                if cancel_event is not None and cancel_event.is_set():
                    return WaitStatus.CANCELLED, None
                let_begin()
                return WaitStatus.CANCELLED, _RETRACTED
            if current.expires_at == 0 and (time.monotonic() - last_kv_refresh) >= 120.0:
                last_kv_refresh = time.monotonic()
                bridge.publish_open_wait(
                    current,
                    session_id=owner.session_id,
                    workspace_id=str((current.request or {}).get("workspace_id") or ""),
                )
            wait_timeout = _POLL_SECONDS if cancel_event is not None else 1.0
            if current.expires_at > 0:
                wait_timeout = min(wait_timeout, current.expires_at - time.time())
            settled_ev.wait(max(0.005, wait_timeout))
    finally:
        bridge.unregister_wait_event(wait.wait_id, settled_ev)


def live_owner_from(execution_context: Optional[Mapping[str, Any]], session_id: str,
                    producer: str) -> Optional[LiveOwner]:
    """The live owner of the attempt a turn runs in, or None outside an execution."""
    hook = (execution_context or {}).get("safe_point_hook")
    attempt = getattr(hook, "attempt", None)
    if attempt is None:
        return None
    return LiveOwner(
        session_id=session_id, execution_id=attempt.execution_id, attempt_id=attempt.attempt_id,
        generation=int(attempt.generation), producer_id=f"{producer}:{attempt.attempt_id}",
        store=getattr(getattr(hook, "driver", None), "executions", None),
    )
