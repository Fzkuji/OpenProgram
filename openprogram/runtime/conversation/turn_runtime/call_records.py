"""The record of a call that a reply's model made: what it sent and what it read."""
from __future__ import annotations

import time
from typing import Any, Mapping

from openprogram.state.store.session.nodes import MODEL_CALL, ROLE_CODE, Call, call_as_read, model_side


def record_call(
    store: Any, req: Any, reply_id: str, tool_call_id: str, *,
    name: str, sent: Any, result: str, programs: Mapping[str, str],
    is_error: bool, outcome: str | None, status: str | None = None,
    details: dict | None = None, media: list | None = None,
) -> None:
    """Put the end of one of the reply's calls on record. Every later request sends it from there.

    An ordinary tool's call gets its node here. A Program has written the
    node of its call itself, mostly from a process of its own, with what it
    ran with and what it returned; what the model sent and read is added
    beside that (``nodes.call_as_read``). A Program that never started has no
    node, so its call is recorded like any other. ``programs`` names the
    tools that run a Program, with the ``expose`` of each: the turn's
    Programs, and ``program``, whose call is a call of the one it names. A
    Program declared ``hidden`` leaves no record. The first end of a call is
    the one that stays.
    """
    from openprogram.state.memory.policy import stamp
    from openprogram.state.store import SessionNodeWriter

    end: dict[str, Any] = {"is_error": is_error, "outcome": outcome}
    if details:
        end["details"] = details
    if media:
        end["media"] = media
    if name in programs:
        if programs[name] == "hidden":
            return
        own = _own_record(store, req.session_id, reply_id, tool_call_id)
        if own is not None:
            store.merge_node(req.session_id, own, lambda node: None if call_as_read(node) is not None else {
                "metadata": {**model_side(node, name=name, input=sent, result=result), **end}})
            return
    node_id = f"{reply_id}_t_{tool_call_id}"
    if store.message_exists(req.session_id, node_id):
        return
    SessionNodeWriter(store, req.session_id).append(Call(
        id=node_id,
        created_at=time.time(),
        role=ROLE_CODE,
        name=name,
        input=sent,
        output=result,
        caller=reply_id,
        metadata={
            **stamp(req),
            "tool_call_id": tool_call_id,
            **end,
            **({"status": status} if status else {}),
        },
    ))


def record_interrupted(store: Any, req: Any, reply_id: str, continuation: Any, programs: Mapping[str, str]) -> None:
    """Put the answer of the call a crash cut off on record, when the turn goes on by telling the model so."""
    answer = getattr(continuation, "interrupted_result", None)
    if answer is None:
        return
    sent = next((part.arguments for part in continuation.assistant_message.content
                 if part.type == "toolCall" and part.id == answer.tool_call_id), {})
    record_call(
        store, req, reply_id, answer.tool_call_id,
        name=answer.tool_name, sent=sent, result=answer.content[0].text,
        programs=programs, is_error=True, outcome="interrupted", status="interrupted",
    )


def _own_record(store: Any, session_id: str, reply_id: str, tool_call_id: str) -> str | None:
    """The node a Program wrote for this call, or None: it never started, or could not write.

    A provider may use an id again in one reply, so a node that has no answer yet comes first.
    """

    def find(index: Any) -> str | None:
        answered = None
        for child in list(index.children_by_caller.get(reply_id, ())):
            node = index.nodes_by_id.get(child)
            metadata = (node.metadata or {}) if node is not None else {}
            if metadata.get("tool_call_id") != tool_call_id or MODEL_CALL not in metadata:
                continue
            if "result" not in metadata[MODEL_CALL]:
                return child
            answered = child
        return answered

    # The Program's process wrote it: what this process has read of the session lacks it.
    store.invalidate_cache(session_id)
    return store.read_index(session_id, find)
