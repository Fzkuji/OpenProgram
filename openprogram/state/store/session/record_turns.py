"""What a running turn writes into the record of its conversation, and reads back to go on.

A reply (``llm`` node) holds each response of the model as its parts and a
``round`` where it ended. What the turn needs to go on after its process died
stands with the thing it is about:

* the ``round``: the fields of the message besides its content, ``action_id``,
  ``execution``, ``loaded`` (the deferred tools loaded by then), ``snapshot``
  (what the request was made with, once per content in the space ``prompt``),
  ``failed``; and ``content`` where the parts do not say the message exactly;
* the node of a call: ``pending`` once the model made it, ``running`` with
  ``started`` once it may have an effect, and over with a ``RECEIPT``, the
  fields of the result message that its bodies do not say. ``resumes``,
  ``file_evidence``, ``failures`` and ``loaded`` are what the turn knew then;
* the message of the user that arrived meanwhile: a ``steer`` part, and a
  ``RECEIPT`` where the model was sent more than its text;
* ``run.turns/<execution>``: the messages of the turn an execution is at.

A call has finished when it has a receipt. A place in a turn is the number of
parts up to it and how many calls of the last response had finished.

docs/reference/design/runtime/session/conversation-record.html
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any, Mapping, Optional

from openprogram.state.store.record import reading
from openprogram.state.store.record.database import Purged
from openprogram.state.store.record.files import Files
from openprogram.state.store.record.nodes import Node, Part
from openprogram.state.store.record.packing import dumps
from openprogram.state.store.record.schema import OUTPUT
from openprogram.state.store.record.write import Write

from .record_form import RECEIPT, UNSEEN
from .record_nodes import _attrs, _parts, _set_bodies, _set_parts, in_parts

#: The turn an execution is at: ``run.turns/<execution>``.
TURNS = "run.turns"
PROMPT = "prompt"
#: Parts of a snapshot that are large and the same in every turn of a conversation.
_SHARED = ("system_prompt", "tools")
_STEER = ("steer", "x.steering")
_BETWEEN = (*_STEER, "note")


# Writing


def end_response(w: Write, reply: int, reply_id: str, blocks: list[dict[str, Any]],
                 about: Mapping[str, Any]) -> tuple[int, list[int]]:
    """The model finished a response: what was streamed of it becomes ``blocks``, its calls wait, and a ``round`` ends it.

    Returns how many parts the reply has now, and the numbers of the calls.
    """
    in_parts(w, reply)
    first = response_start(w, reply)
    _set_parts(w, reply, reply_id, _parts(w, reply, after=first - 1, with_bodies=True), blocks, made=True)
    for idx, in w.sql("SELECT idx FROM part WHERE node=? AND form='open'", (reply,)).fetchall():
        w.close_part(reply, idx)
    end = w.part(reply, "round", attrs=about)
    return end + 1, [part.node.n for part in _calls(_parts(w, reply, after=first - 1)[:-1]) if part.node is not None]


def response_start(w: Write, reply: int) -> int:
    """The number of the first part of a reply that belongs to no finished response and is no message between rounds."""
    first = w.sql("SELECT coalesce(max(idx) + 1, 0) FROM part WHERE node=? AND type='round'", (reply,)).fetchone()[0]
    for idx, type in w.sql("SELECT idx, type FROM part WHERE node=? AND idx>=? ORDER BY idx", (reply, first)).fetchall():
        if type not in _BETWEEN:
            return idx
        first = idx + 1
    return first


def start_call(w: Write, call: int, facts: Mapping[str, Any]) -> None:
    """The call runs, also one whose reply was closed before and goes on: how it ended then is no longer so, and it waits for nothing."""
    w.set(call, status=_unless_its_own(w, call, "running"), attrs={"started": True, "outcome": None, "waits_for": None, **facts})


def suspend_call(w: Write, call: int, waits_for: str | None = None) -> None:
    """The call goes on by running again. ``waits_for`` is the kind of the wait it has to pass before it begins;
    None for a call that began and stopped at a boundary of its own."""
    w.set(call, status=_unless_its_own(w, call, "suspended"), attrs={"started": None, "waits_for": waits_for})


def withhold_call(w: Write, call: int) -> None:
    """What the call waited for did not let it begin. It has not begun, so it did not run if its reply ends now."""
    w.set(call, status=_unless_its_own(w, call, "pending"), attrs={"started": None, "waits_for": None})


def _unless_its_own(w: Write, call: int, status: str) -> str | None:
    """A Program that wrote the node of its call keeps the node's status itself."""
    return status if "announced" in (_attrs(w, call).get("form") or {}) else None


def end_call(w: Write, call: int, result: Mapping[str, Any], facts: Mapping[str, Any]) -> None:
    """Keep of a result message what the call's node does not say. ``Conversation`` readers got it from the node before this."""
    attrs = _attrs(w, call)
    if "announced" in (attrs.get("form") or {}):
        # Nobody wrote a node of its own for it, such as for a Program that leaves no record.
        _set_bodies(w, call, {OUTPUT: text_of_result(result)})
        w.set(call, status="failed" if result.get("is_error") else "done", attrs={"is_error": bool(result.get("is_error"))})
    w.set(call, attrs={"started": True, **facts})
    node = reading.node_by_n(w._db, call)
    assert node is not None
    node.bodies = reading.bodies(w._db, w.database.files, call)
    # Never empty: that it is there says the call has finished.
    _set_bodies(w, call, {RECEIPT: {"timestamp": None, **_beyond(result, _result_said(node))}})


def steer(w: Write, reply: int, message: int, sent: Mapping[str, Any]) -> bool:
    """A message of the user arrived during the turn and the model is given it next. False when that was noted before."""
    if w.sql("SELECT 1 FROM part WHERE node=? AND type='steer' AND ref=?", (reply, message)).fetchone():
        return False
    in_parts(w, reply)
    said = _message_said("".join(part.text or "" for part in _parts(w, message) if part.type == "text"))
    _set_bodies(w, message, {RECEIPT: _beyond(sent, said) or None})
    w.part(reply, "steer", ref=message)
    return True


def runtime_note(w: Write, reply: int, text: str) -> None:
    """An unshown note the runtime gave the model between two responses of this turn."""
    in_parts(w, reply)
    w.part(reply, "note", text)


def keep_turn(w: Write, reply: int, execution: str, turn: Mapping[str, Any]) -> None:
    """The turn an execution is at, after the ones it finished, which a hook at their end made it go on from."""
    held = w.get(TURNS, execution) or {}
    replies = [id for id in held.get("replies") or () if id != turn["assistant_message_id"]]
    value = {"turn": dict(turn), "replies": [*replies, turn["assistant_message_id"]]}
    if held != value:
        w.put(TURNS, execution, value, node=reply)


def keep_snapshot(w: Write, snapshot: Mapping[str, Any]) -> str:
    """Store what a request was made with, each content once; its digest."""
    value = dict(snapshot)
    for name in _SHARED:
        if value.get(name):
            value[name] = _once(w, value[name])
    return _once(w, value)


def _once(w: Write, value: Any) -> str:
    digest = hashlib.sha256(dumps(value).encode("utf-8", "surrogatepass")).hexdigest()
    if not w.sql("SELECT 1 FROM item WHERE space=? AND key=? AND value IS NOT NULL", (PROMPT, digest)).fetchone():
        w.put(PROMPT, digest, value)
    return digest


def is_begun(w: Write, reply: int) -> bool:
    return w.sql("SELECT 1 FROM part WHERE node=? LIMIT 1", (reply,)).fetchone() is not None


def go_back(w: Write, reply: int, parts: int) -> None:
    """Take away what a reply got after its first ``parts`` parts, such as half a response, but no message between rounds."""
    gone = {part.idx: None for part in _parts(w, reply, after=parts - 1) if part.type not in _BETWEEN}
    if gone:
        w.correct(reply, parts=gone, revised=True)


def copy_up_to(w: Write, source: int, parts: int, answered: int, started: Iterable[int], reply: int, reply_id: str) -> None:
    """Begin a reply with the first ``parts`` parts of another one, whose turn goes on here in its own way.

    A finished call is the same call in both. The ones after ``answered`` of
    the last response are made anew, because each turn runs its own; what
    had ``started`` of them has an unknown outcome here too.
    """
    in_parts(w, reply)
    found = [part for part in _parts(w, source, with_bodies=True) if part.idx < parts]
    calls = _calls(found, last=True)
    waiting = {part.idx: at in started for at, part in enumerate(calls) if at >= answered}
    for part in found:
        if part.idx in waiting:
            assert part.node is not None
            block = {"type": "tool", "tool": _name_of(part.node), "tool_call_id": part.node.attrs.get("tool_call_id"),
                     "input": part.node.seen_input}
            _set_parts(w, reply, reply_id, [], [block], made=True)
            if waiting[part.idx]:
                call = _calls(_parts(w, reply))[-1].node
                assert call is not None
                start_call(w, call.n, {key: part.node.attrs[key] for key in ("resumes", "file_evidence") if key in part.node.attrs})
        elif part.type not in ("view", "file"):
            w.part(reply, part.type, part.text if part.type not in _STEER or "text" in part.attrs else None,
                   ref=part.node.n if part.node is not None else None, attrs=part.attrs or None)


# Reading


@dataclass
class CallRecord:
    n: int
    tool_call_id: str
    name: str
    started: Optional[dict[str, Any]]
    result: Optional[dict[str, Any]]
    is_error: bool = False
    outcome: Optional[str] = None
    facts: dict[str, Any] = field(default_factory=dict)


@dataclass
class RoundRecord:
    first: int                  # the number of its first part
    end: int                    # the number after its ``round``
    about: dict[str, Any]
    message: dict[str, Any]
    calls: list[CallRecord]
    steers: list[dict[str, Any]] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)


@dataclass
class TurnRecords:
    """A reply as the turn that writes it needs it."""

    rounds: list[RoundRecord] = field(default_factory=list)
    steers_before: list[dict[str, Any]] = field(default_factory=list)
    notes_before: list[str] = field(default_factory=list)
    parts: int = 0              # the number after the last part that a turn goes on from
    snapshot: dict[str, Any] = field(default_factory=dict)
    again: int | None = None    # the number of the first part of the failed responses at the end that were left out


def answered(calls: Iterable[Any]) -> int:
    """How many calls have finished: results are recorded in the order the model made the calls."""
    calls = list(calls)
    return next((at for at, call in enumerate(calls) if call.result is None), len(calls))


def turn_of(db: sqlite3.Connection, execution: str) -> dict[str, Any]:
    return dict((reading.item(db, TURNS, execution) or {}).get("turn") or {})


def replies_of(db: sqlite3.Connection, executions: Iterable[str]) -> list[str]:
    """The replies these executions wrote."""
    found = [id for execution in executions for id in (reading.item(db, TURNS, execution) or {}).get("replies") or ()]
    return list(dict.fromkeys(found))


def read_reply(db: sqlite3.Connection, files: Files, reply_id: str, *, parts: int | None = None,
               answered: int | None = None, started: Iterable[int] = (), again: bool = False) -> TurnRecords:
    """The finished responses of a reply and what came between them, up to a place in it.

    ``again``: without those that failed at the end, because the model is asked again there.
    """
    found = TurnRecords()
    node = reading.node_by_id(db, reply_id)
    if node is None:
        return found
    if node.status == "purged":
        raise Purged(reply_id)
    held: list[Part] = []
    begins = 0
    for part in reading.parts(db, files, node, before=parts, with_bodies=True):
        if part.type in _STEER:
            message = _steer_of(db, files, part)
            (found.rounds[-1].steers if found.rounds else found.steers_before).append(message)
            if not held:
                begins = found.parts = part.idx + 1
        elif part.type == "note":
            if part.text:
                (found.rounds[-1].notes if found.rounds else found.notes_before).append(part.text)
            if not held:
                begins = found.parts = part.idx + 1
        elif part.type == "round":
            calls = [_call_of(call) for call in _calls(held)]
            found.rounds.append(RoundRecord(begins, part.idx + 1, dict(part.attrs), _message_of(part.attrs, held), calls))
            held, begins = [], part.idx + 1
            found.parts = part.idx + 1
        elif part.type not in UNSEEN:
            held.append(part)
    asked_with = found.rounds[-1].about.get("snapshot") if found.rounds else None
    while again and found.rounds and found.rounds[-1].about.get("failed"):
        failed = found.rounds.pop()
        found.again = failed.first
        (found.rounds[-1].steers if found.rounds else found.steers_before).extend(failed.steers)
        (found.rounds[-1].notes if found.rounds else found.notes_before).extend(failed.notes)
    if found.rounds:
        if answered is not None:
            for at, call in enumerate(found.rounds[-1].calls[answered:], answered):
                call.result, call.facts = None, {}
                call.started = call.started if at in started else None
        found.snapshot = _snapshot_of(db, asked_with)
    return found


def _calls(parts: list[Part], *, last: bool = False) -> list[Part]:
    """The calls a turn runs itself, of these parts, or of the ``last`` response in them."""
    found: list[Part] = []
    for part in parts:
        if part.type == "round":
            ended, found = found, []
        elif part.type == "call" and not part.attrs.get("provider_executed"):
            found.append(part)
    return ended if last else found


def _snapshot_of(db: sqlite3.Connection, digest: Any) -> dict[str, Any]:
    value = dict(reading.item(db, PROMPT, digest) or {}) if isinstance(digest, str) else {}
    for name in _SHARED:
        if isinstance(value.get(name), str) and value[name]:
            value[name] = reading.item(db, PROMPT, value[name])
    return value


def _call_of(part: Part) -> CallRecord:
    node = part.node
    assert node is not None
    if node.status == "purged":
        raise Purged(node.id)
    attrs = node.attrs
    receipt = node.bodies.get(RECEIPT)
    name, named = _name_of(node), str(attrs.get("tool_call_id") or "")
    result = None if receipt is None else {**_result_said(node), **receipt}
    facts = {key: attrs[key] for key in ("resumes", "file_evidence", "failures", "loaded") if key in attrs}
    started = None
    if attrs.get("started"):
        started = {"tool_call_id": named, "tool_name": name,
                   **{key: facts[key] for key in ("resumes", "file_evidence") if key in facts}}
    return CallRecord(node.n, named, name, started, result, bool(attrs.get("is_error")), attrs.get("outcome"), facts)


def _steer_of(db: sqlite3.Connection, files: Files, part: Part) -> dict[str, Any]:
    if part.node is None:       # the message was deleted since; the reply still says what it was
        return {"command_id": None, "message_id": part.attrs.get("message_id"),
                "message": {"role": "user", "content": [{"type": "text", "text": part.text or ""}], "timestamp": 0}}
    receipt = reading.bodies(db, files, part.node.n).get(RECEIPT) or {}
    text = part.attrs.get("text", part.text)
    return {"command_id": part.node.attrs.get("command_id"), "message_id": part.node.id,
            "message": {"timestamp": 0, **_message_said(text or ""), **receipt}}


# A message and its parts

#: What a block of the kinds a client is shown says of an item of the message.
_TEXT = {"text_signature": "signature", "citations": "citations"}
_THINKING = {"thinking_signature": "signature", "redacted": "redacted", "reasoning_field": "reasoning_field"}


def fields_of_message(message: Mapping[str, Any], blocks: list[dict[str, Any] | None]) -> dict[str, Any]:
    """What a ``round`` keeps of a message. ``blocks`` has the block of each item of its content, ``None`` for one without."""
    about = {key: value for key, value in message.items()
             if key not in ("role", "content") and value is not None and not (key == "failover" and not value)}
    beside: list[Any] = []
    for item, block in zip(message.get("content") or (), blocks, strict=True):
        said = None if block is None else _item_said(block)
        item = _without_none(item)
        if said is None:
            beside.append({"=": item})
        elif item == said:
            beside.append(None)
        elif all(item.get(key) == value for key, value in said.items()):
            beside.append({"+": {key: value for key, value in item.items() if key not in said}})
        else:
            beside.append({"=": item, "part": True})
    if any(entry is not None for entry in beside):
        about["content"] = beside
    return about


def _message_of(about: Mapping[str, Any], parts: list[Part]) -> dict[str, Any]:
    said = [item for part in parts if (item := _item_said(_as_block(part))) is not None]
    content: list[Any] = said
    if (beside := about.get("content")) is not None:
        content, following = [], iter(said)
        for entry in beside:
            if entry is None:
                content.append(next(following))
            elif "+" in entry:
                content.append({**next(following), **entry["+"]})
            else:       # it says the whole item, whether a part stands for it or not
                content.append(entry["="])
                if entry.get("part"):
                    next(following)
    return {"role": "assistant", "content": content,
            **{key: value for key, value in about.items() if key not in _ROUND_ONLY}}


#: What a ``round`` says besides the fields of the message.
_ROUND_ONLY = frozenset({"content", "action_id", "execution", "loaded", "snapshot", "failed", "prompt", "tools"})


def _as_block(part: Part) -> dict[str, Any]:
    if part.type == "call" and part.node is not None:
        return {"type": "tool", "tool": _name_of(part.node),
                "tool_call_id": part.node.attrs.get("tool_call_id"), "input": part.node.seen_input, **part.attrs}
    return {"type": part.type, "text": part.text, **part.attrs}


def _item_said(block: Mapping[str, Any]) -> dict[str, Any] | None:
    """The item of a message that a block says, without its empty fields; ``None`` for a card of something else."""
    kind = block.get("type")
    if kind in ("text", "thinking"):
        names = _TEXT if kind == "text" else _THINKING
        return {"type": kind, kind: block.get("text") or "",
                **{name: block[key] for name, key in names.items() if block.get(key) is not None}}
    if kind == "tool" and not block.get("provider_executed"):
        sent = block.get("input")
        try:
            arguments = json.loads(sent) if isinstance(sent, str) else sent
        except ValueError:
            arguments = sent
        return {"type": "toolCall", "id": block.get("tool_call_id"), "name": block.get("tool"),
                "arguments": {} if arguments is None else arguments}
    return None


def text_of_result(result: Mapping[str, Any]) -> str:
    """The text of a result message as the node of its call holds it (``tool_calls.record.text_to_keep``)."""
    return "\n".join(item["text"] for item in result.get("content") or ()
                     if isinstance(item, Mapping) and item.get("text"))


def _name_of(node: Node) -> str:
    return (node.attrs.get("form") or {}).get("seen_name") or node.name or ""


def _result_said(node: Node) -> dict[str, Any]:
    """The result message of a call as far as its node says it."""
    text = node.seen_output
    return {"role": "toolResult", "tool_call_id": str(node.attrs.get("tool_call_id") or ""), "tool_name": _name_of(node),
            "content": [{"type": "text", "text": text}] if isinstance(text, str) and text else [],
            "is_error": bool(node.attrs.get("is_error"))}


def _message_said(text: str) -> dict[str, Any]:
    return {"role": "user", "content": [{"type": "text", "text": text}]}


def _beyond(message: Mapping[str, Any], said: Mapping[str, Any]) -> dict[str, Any]:
    """The fields of a message that are not what its node says."""
    return {key: value for key, value in message.items()
            if value is not None and not (key in said and _without_none(value) == said[key])}


def _without_none(value: Any) -> Any:
    """A dump of a message without the fields it leaves empty; what a tool was given stays as it is."""
    if isinstance(value, dict):
        return {key: held if key == "arguments" else _without_none(held) for key, held in value.items() if held is not None}
    return [_without_none(item) for item in value] if isinstance(value, list) else value


__all__ = [
    "CallRecord", "RoundRecord", "TurnRecords", "answered", "copy_up_to", "end_call", "end_response",
    "fields_of_message", "go_back", "is_begun", "keep_snapshot", "keep_turn", "read_reply", "replies_of", "response_start", "runtime_note", "start_call", "steer",
    "suspend_call", "text_of_result", "turn_of", "withhold_call",
]
