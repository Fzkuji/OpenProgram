"""The state of a tool call: the one reading of what is recorded of it, and its words.

=========  ==================================================================
state      recorded
=========  ==================================================================
queued     the model made the call and it has not begun
waiting    it stopped until something comes in; ``reason`` says what: a
           person's ``approval``, ``access`` to the system or an ``answer``
running    it runs
done       it ended with a result
failed     it ended with an error
not_run    it never began; ``reason`` is ``declined``, with the ``note`` of the
           person who declined it, or ``blocked`` by a rule, a mode or a limit
stopped    it was cut off by a stop
unknown    nobody knows how far it came
=========  ==================================================================

docs/reference/design/runtime/session/conversation-record.html
"""
from __future__ import annotations

from typing import Any, Literal, Mapping

CallState = Literal["queued", "waiting", "running", "done", "failed", "not_run", "stopped", "unknown"]
CallReason = Literal["approval", "access", "answer", "declined", "blocked"]

#: What a node's status and a call's ``outcome`` say, by either's word.
_STATES = {
    "pending": "queued", "suspended": "waiting", "running": "running",
    "completed": "done", "success": "done", "done": "done", "failed": "failed", "error": "failed",
    "not_started": "not_run", "cancelled": "stopped", "stopped": "stopped",
    "interrupted": "unknown", "unknown": "unknown",
}
#: The states of a call that is not over.
OPEN = frozenset({"queued", "waiting", "running"})
#: The kinds of a wait that ask for no answer.
_WAITS = {"approval": "approval", "system_access": "access"}
#: The codes of a refusal that is a person's no.
_DECLINED = frozenset({"APPROVAL_DENIED", "SANDBOX_ESCALATION_NOT_APPROVED"})

#: The states in words, by language.
WORDS: dict[str, dict[str, str]] = {
    "en": {"queued": "queued", "waiting": "waiting", "running": "running", "done": "done", "failed": "failed",
           "not_run": "not run", "stopped": "stopped", "unknown": "outcome unknown"},
    "zh": {"queued": "排队中", "waiting": "等待中", "running": "运行中", "done": "完成", "failed": "失败",
           "not_run": "未运行", "stopped": "已停止", "unknown": "结果未知"},
}


def state_of_call(status: str, outcome: Any = None, is_error: bool = False, details: Any = None,
                  waits_for: str | None = None) -> dict[str, str]:
    """``state``, with ``reason`` and ``note`` where they are known.

    ``status`` is that of the call's node in the record, and ``outcome``
    counts before it. ``details`` are those of the result, where a refusal
    says who refused (``runtime/permissions/refusal.py``), and ``waits_for``
    is the kind of the wait a suspended call is at.
    """
    state = (_STATES.get(outcome) if isinstance(outcome, str) else None) or _STATES.get(status, "unknown")
    if state == "done" and is_error:
        state = "failed"
    found = {"state": state}
    if state == "waiting" and waits_for:
        found["reason"] = _WAITS.get(waits_for, "answer")
    elif state == "not_run" and isinstance(details, Mapping) and details.get("layer"):
        declined = details.get("reason_code") in _DECLINED
        found["reason"] = "declined" if declined else "blocked"
        if declined and details.get("person_note"):
            found["note"] = details["person_note"]
    return found


def state_of_block(block: Mapping[str, Any]) -> dict[str, str]:
    """The state of a call of which only its block is known: a provider ran it, or no record holds its reply."""
    ended = (block.get("result") is not None or block.get("outcome") is not None or block.get("is_error")
             or block.get("provider_executed") is True)
    return state_of_call("done" if ended else "running", block.get("outcome"), bool(block.get("is_error")))


__all__ = ["OPEN", "WORDS", "state_of_block", "state_of_call"]
