"""The parent side of a child process's questions to the user."""
from __future__ import annotations

import logging
import queue
import threading
import time

_log = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# user-input subprocess bridge (parent side) — Phase 2
# ---------------------------------------------------------------------------
#
# The child sends its question here and this process opens the durable wait,
# fenced to the attempt it spawned the child for. It emits the durable request
# for presentation, then forwards only its terminal outcome back to the child.

def _bridge_question_to_parent(
    data, answer_queue, pending_qids, lock, *,
    parent_session_id: str | None = None,
    execution_id: str | None = None,
    attempt_id: str | None = None,
    generation: int | None = None,
    producer_id: str | None = None,
    forms=None,
) -> None:
    """Open the wait of a child's question, show it and give the outcome back.

    ``forms`` holds the child's protected forms (``approvals.secure_input.ChildForms``)."""
    try:
        from openprogram.runtime.execution import default_store
        from openprogram.runtime.execution.waits import DurableWaitStore
        from openprogram.runtime.agent.questions import emit_question_asked
    except Exception:
        return

    qid = data.get("id")
    if not qid or not parent_session_id or not execution_id:
        return

    waits = DurableWaitStore(default_store())
    secure = data.get("kind") == "secure_input" and forms is not None
    if data.get("taken_back"):
        # The page or command of a protected form went on: the form closes.
        if waits.cancel_live_waits(execution_id=execution_id, attempt_id=attempt_id, generation=generation,
                                   producer_id=producer_id, wait_id=str(qid)):
            from openprogram.runtime.agent.questions import retract_question
            retract_question(str(qid))
        return
    if data.get("session_id") != parent_session_id or attempt_id is None:
        wait = None
    else:
        try:
            wait = waits.open_wait(
                execution_id=execution_id, attempt_id=attempt_id, generation=generation,
                kind=str(data["kind"]), request=dict(data["request"]),
                policy_snapshot={"version": 1, "mode": "live", "producer_id": producer_id},
                expires_at=float(data["expires_at"]), wait_id=str(qid),
            )
        except Exception:
            _log.warning("question %s from a subprocess was refused", qid, exc_info=True)
            wait = None
    if wait is None:
        try:
            answer_queue.put({"id": qid, "outcome": "cancelled", "value": None}, block=False)
        except (queue.Full, ValueError):
            _log.debug("refusal of question %s not sent to child", qid, exc_info=True)
        return
    execution = default_store().get_execution(execution_id)
    if execution is None or execution.session_id != parent_session_id:
        return
    if wait.policy_snapshot.get("mode") == "live":
        from openprogram.runtime.execution.attempts import AttemptStore
        owner = AttemptStore(default_store()).get(wait.attempt_id)
        if (wait.status.value not in {"open", "claimed"}
                or execution.status.value != "running"
                or execution.current_attempt_id != wait.attempt_id
                or execution.owner_lease.get("generation") != wait.generation
                or owner is None or owner.status.value != "active"):
            return
    with lock:
        pending_qids.add(qid)
    if secure:
        forms.open(str(qid), list(data.get("names") or ()))

    # The outbound frame is projected from the persisted request, rather than
    # trusting mutable child envelope fields.
    forwarded = dict(wait.request)
    forwarded.update({
        "id": wait.wait_id,
        "kind": wait.kind,
        "session_id": parent_session_id,
        "execution_id": wait.execution_id,
        "wait_generation": wait.claim_generation,
        "expected_version": execution.status_version,
        "created_at": wait.created_at,
        "expires_at": wait.expires_at,
    })
    emit_question_asked(forwarded)

    def _wait_and_forward() -> None:
        res = None
        while res is None:
            try:
                current = waits.get_wait(str(qid))
            except Exception:
                current = None
            if current is None:
                break
            if current.status.value not in {"open", "claimed"}:
                outcomes = {
                    "resolved": "answered", "declined": "declined",
                    "expired": "timeout", "cancelled": "cancelled",
                }
                res = (outcomes[current.status.value], current.answer)
                break
            time.sleep(0.1)
        with lock:
            pending_qids.discard(qid)
        if secure:
            forms.close(str(qid))
        outcome, value = res if res is not None else ("declined", None)
        try:
            answer_queue.put({"id": qid, "outcome": outcome, "value": value},
                             block=False)
        except (queue.Full, ValueError):
            # Queue.put(block=False): Full when full, ValueError once the child
            # exited and the queue closed; the child question then times out.
            _log.debug("answer for question %s not sent to child", qid, exc_info=True)

    threading.Thread(target=_wait_and_forward, daemon=True).start()
