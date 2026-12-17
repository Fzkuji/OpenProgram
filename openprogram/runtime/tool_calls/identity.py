"""Which tool call the running code belongs to, and whose record is the call's.

The host side of a call and the tool wrappers (``@function``, Agent methods)
bind these around a tool's body, so the body can tie what it emits to the
block drawn for its call (``task`` anchors its spawn card on the right
timeline row).

``_current_tool_call_id`` is the provider's wire ``tool_call_id``, which a
provider may use again in a later turn. ``_current_tool_call_occurrence_id``
names this one occurrence and is what the session graph records.

A call has one record in the session graph. Where the tool is an Agent
method, the method's own node is that record, and it takes the identity:
``_tool_call_identity_consumed`` is false until it does, so nothing the method
calls takes it again. Where the tool is any other code, whoever runs the call
writes the record, and the identity counts as taken from the start.

``_inside_tool_call_id`` is the model's call that the running code works in
while no node of that code stands for it: the body of an ordinary tool, and
what a tool runs for itself (a Program that code calls). A node such code
adds names the call (``within_tool_call_id``), because the model read the
call's result and not what happened inside. It is ``None`` once a node of its
own is open, which what runs below hangs from.

``openprogram.runtime.agent.scopes.state`` binds the same objects.
"""
from __future__ import annotations

from contextvars import ContextVar
from typing import Optional

_current_tool_call_id: ContextVar[Optional[str]] = ContextVar(
    "_current_tool_call_id", default=None,
)
_current_tool_call_occurrence_id: ContextVar[Optional[str]] = ContextVar(
    "_current_tool_call_occurrence_id", default=None,
)
_tool_call_identity_consumed: ContextVar[bool] = ContextVar(
    "_tool_call_identity_consumed", default=False,
)
_inside_tool_call_id: ContextVar[Optional[str]] = ContextVar(
    "_inside_tool_call_id", default=None,
)


def for_another_process() -> dict[str, Optional[str]]:
    """What a process that runs the tool of the current call has to know, to
    record it as this process would. ``take_over`` binds it there."""
    return {
        "occurrence_id": _current_tool_call_occurrence_id.get(),
        "inside": _inside_tool_call_id.get(),
    }


def take_over(identity: "dict[str, Optional[str]] | None") -> None:
    """Bind what ``for_another_process`` gave; nothing for a call no model made."""
    for variable, key in ((_current_tool_call_occurrence_id, "occurrence_id"), (_inside_tool_call_id, "inside")):
        variable.set((identity or {}).get(key))
