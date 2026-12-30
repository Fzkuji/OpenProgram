"""The one way to read what a message holds: its parts, its calls and its facts.

A reply is an ordered list of parts. :func:`parts_of` and :func:`calls_of`
name them the way the conversation's record does
(``openprogram/state/store/record/``), and every reader of a reply asks here:
how a reply is stored is known to this file, to ``record_form.py`` and to what
writes it. A node read from its record is answered from the parts there. A node
or row made in memory has ``metadata.extra`` with ``blocks`` and ``tool_calls``,
or the same two keys on the metadata itself.

Each function takes a node (``Call``) or the message row made from one.

docs/reference/design/runtime/session/conversation-record.html
"""
from __future__ import annotations

import json
from collections.abc import Iterable, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any

from openprogram.state.messages.call_state import state_of_block, state_of_call
from openprogram.state.store.session.nodes import MODEL_CALL, ROLE_CODE, call_as_read
from openprogram.state.store.session.record_form import state_of
from openprogram.state.store.session.unread import UNREAD, UnreadDict


@dataclass(slots=True)
class CallView:
    """One call of a tool.

    ``input`` and ``output`` are the tool's own: what it ran with and what it
    returned. ``seen_input`` and ``seen_output`` are what the model sent and
    what it read, which is also what the chat shows. They differ for a Program
    a model called; a reply records only what was seen.
    """

    id: str | None                # the id the model gave it
    name: str | None              # the tool, as the model named it
    input: Any
    output: Any                   # nothing while it runs
    seen_input: Any
    seen_output: Any
    status: str                   # its state (``state/messages/call_state.py``)
    error: bool                   # what the model read was an error


@dataclass(slots=True)
class Part:
    """One piece of a reply, in its order.

    Types: ``text``, ``thinking``, ``call``, ``steer`` (a message that arrived
    during the turn) and ``round`` (one response of the model ends here). An
    unknown type is kept with its text and attributes.
    """

    type: str
    text: str | None = None
    call: CallView | None = None
    attrs: dict[str, Any] = field(default_factory=dict)


# Reading ``extra``

# The ``extra`` strings already parsed inside :func:`parsed_once`, by the
# string object: ``id(text) -> (text, parsed)``. The entry keeps the string
# alive, so its id names no other string while the entry stands.
_parsed: ContextVar[dict[int, tuple[str, Any]] | None] = ContextVar("parsed_extras", default=None)


@contextmanager
def parsed_once() -> Iterator[None]:
    """Parse each ``extra`` string once for as long as the block runs.

    A turn's projection asks for one reply's parts and facts in several places,
    and a reply's ``extra`` holds every tool result of the turn, so parsing it
    is most of what the projection costs. Inside the block every reader of one
    string gets values of the same parse: readers must not change them.
    """
    if _parsed.get() is not None:
        yield
        return
    token = _parsed.set({})
    try:
        yield
    finally:
        _parsed.reset(token)


def _holder(node: Any) -> Mapping[str, Any]:
    """Where the node or row keeps ``extra`` and the facts beside it."""
    return node if isinstance(node, Mapping) else (getattr(node, "metadata", None) or {})


def _recorded(node: Any) -> Any:
    """Where the record has the parts of a node, while nobody set them on the node itself."""
    source = getattr(node, "_source", None)
    if source is None or node.role == ROLE_CODE:
        return None
    # ``dict.get`` reads neither: it gives ``UNREAD`` for a value the record still has.
    held = node.metadata
    changed = dict.get(held, "extra", UNREAD) is not UNREAD or dict.get(held, "blocks", UNREAD) is not UNREAD
    return None if changed and node.role != "user" else source


def extra_of(node: Any) -> dict[str, Any]:
    """All ``extra`` holds, for the code that writes or moves it; empty when it
    has none or cannot be parsed. A reader asks the functions below instead."""
    source = _recorded(node)
    if source is not None and isinstance(source.attrs.get("extra") or {}, dict):
        return source.extra()
    extra = _holder(node).get("extra")
    if isinstance(extra, str) and extra:
        seen = _parsed.get()
        known = seen.get(id(extra)) if seen is not None else None
        if known is not None and known[0] is extra:
            extra = known[1]
        else:
            text = extra
            try:
                extra = json.loads(text)
            except (TypeError, ValueError):
                extra = None
            if seen is not None:
                seen[id(text)] = (text, extra)
    return extra if isinstance(extra, dict) else {}


def extra_text(held: dict[str, Any]) -> str:
    """``extra`` as the text that is stored, for a writer that changed what :func:`extra_of` gave."""
    return json.dumps(held, ensure_ascii=False, default=str)


def _names(node: Any, key: str) -> bool:
    """Whether ``extra`` can hold ``key`` at all. A reply's ``extra`` is megabytes
    in a long turn: asked for something it does not hold, it is not parsed."""
    source = _recorded(node)
    if source is not None:
        return key in (source.attrs.get("extra") or {}) or key in ("blocks", "round_start")
    extra = _holder(node).get("extra")
    if not isinstance(extra, str):
        return bool(extra)
    seen = _parsed.get()
    return bool(seen and id(extra) in seen) or f'"{key}"' in extra


def _stored(node: Any, key: str) -> list[Any]:
    """``blocks`` or ``tool_calls``. What ``extra`` holds is the newer one: a
    reply appended whole that is written again gets an ``extra``."""
    source = _recorded(node)
    if source is not None and key == "blocks":
        return source.blocks()
    value = extra_of(node).get(key) or _holder(node).get(key)
    return value if isinstance(value, list) else []


# Parts

#: What a stored block says of its call; every other key is an attribute of the part.
_CALL_KEYS = frozenset({"type", "tool", "tool_call_id", "input", "result", "is_error", "round_start", "runtime_notes"})
_TEXT_KEYS = frozenset({"type", "text", "round_start", "runtime_notes"})


def parts_of(node: Any) -> list[Part]:
    """The parts of a reply in order; empty for one that recorded only its text.

    A reply that marked where each response of the model began has a ``round``
    part where each ended. What the user said between two responses comes
    after the ``round`` of the first.
    """
    blocks = blocks_of(node)
    first_shown = next((block for block in blocks if block.get("type") != "steering"), None)
    marked = bool(first_shown and first_shown.get("round_start"))
    states = call_states_of(node)
    parts: list[Part] = []
    seen_shown = False
    for at, block in enumerate(blocks):
        if marked and seen_shown and block.get("round_start"):
            _end_round(parts)
        parts.append(_part(block, states[at] if at < len(states) else None))
        if block.get("type") != "steering":
            seen_shown = True
    if marked:
        _end_round(parts)
    return parts


def _part(block: Mapping[str, Any], state: Mapping[str, str] | None) -> Part:
    kind = block.get("type")
    if kind == "tool":
        return Part("call", None, _recorded_call(block, state), {key: value for key, value in block.items() if key not in _CALL_KEYS})
    return Part("steer" if kind == "steering" else kind, block.get("text"), None,
                {key: value for key, value in block.items() if key not in _TEXT_KEYS})


def _end_round(parts: list[Part]) -> None:
    at = len(parts)
    while at and parts[at - 1].type in ("steer", "note"):
        at -= 1
    parts.insert(at, Part("round"))


def _mark_aborted_round(parts: list[Part]) -> list[Part]:
    """Tag model-emitted parts of an aborted round so DAG replay preserves
    ``stop_reason='aborted'`` identically to the live steered turn."""
    return [
        Part(item.type, item.text, item.call, {**item.attrs, "aborted": True})
        if item.type not in ("steer", "note") and not item.attrs.get("aborted")
        else item
        for item in parts
    ]


def _split_responses(all_parts: list[Part]) -> list[list[Part]] | None:
    responses: list[list[Part]] = [[]]
    ended = False
    for part in all_parts:
        if part.type == "round":
            ended = True
            if part.attrs.get("failed"):
                # It was asked again: no request holds it. What the user or runtime
                # said before it belongs to the next one.
                responses[-1] = [p for p in responses[-1] if p.type in ("steer", "note")]
            else:
                if part.attrs.get("stop_reason") == "aborted":
                    responses[-1] = _mark_aborted_round(responses[-1])
                responses.append([])
        else:
            responses[-1].append(part)
    if not ended:
        return None
    if all(part.type in ("steer", "note") for part in responses[-1]):
        responses.pop()
    return responses


def _parts_from_marked(items: Iterable[tuple[bool, Iterable[Any], Part]]) -> list[Part]:
    """Assemble ``Part`` entries with ``round`` and ``note`` markers from round-start metadata."""
    out: list[Part] = []
    seen_shown = False
    for is_round_start, notes, part in items:
        if part.type == "note":
            if part.text:
                out.append(part)
            continue
        if part.type == "steer":
            out.append(part)
            continue
        if not seen_shown and not is_round_start:
            return []
        if seen_shown and is_round_start:
            _end_round(out)
        for note_text in notes:
            if isinstance(note_text, str) and note_text:
                out.append(Part("note", note_text))
        out.append(part)
        seen_shown = True
    if seen_shown:
        _end_round(out)
    return out


def _parts_with_notes(node: Any) -> list[Part]:
    """Parts of a reply including unshown mid-turn ``note`` parts for prompt replay."""
    source = _recorded(node)
    if source is not None:
        from openprogram.state.store.session.record_form import UNSEEN, block_from, state_of_part

        raw_parts = source.parts
        if any(raw.type == "round" for raw in raw_parts):
            return [
                Part("round", None, None, dict(raw.attrs)) if raw.type == "round"
                else Part("note", raw.text) if raw.type == "note"
                else _part(block_from(raw), state_of_part(raw))
                for raw in raw_parts
                if raw.type == "round" or (raw.type == "note" and raw.text) or raw.type not in UNSEEN
            ]
        return _parts_from_marked(
            (bool(raw.attrs.get("round_start")), raw.attrs.get("runtime_notes") or (),
             Part("note", raw.text) if raw.type == "note" else _part(block_from(raw), state_of_part(raw)))
            for raw in raw_parts
            if raw.type not in ("view", "file", "round")
        )

    blocks = blocks_of(node)
    states = call_states_of(node)
    return _parts_from_marked(
        (bool(block.get("round_start")), block.get("runtime_notes") or (),
         _part(block, states[at] if at < len(states) else None))
        for at, block in enumerate(blocks)
    )


def responses_of(node: Any, *, include_notes: bool = False) -> list[list[Part]] | None:
    """The parts of each response of the model, or None for a reply that did
    not record where they began."""
    if not _names(node, "round_start") and not _holder(node).get("blocks"):
        return None     # asked of every reply for every request
    return _split_responses(_parts_with_notes(node) if include_notes else parts_of(node))


def block_of(part: Part) -> dict[str, Any]:
    """A part as the clients' frames carry it, without the mark of a response's start."""
    if (call := part.call) is not None:
        return {"type": "tool", "tool": call.name, "tool_call_id": call.id, "input": call.seen_input,
                "result": call.seen_output, "is_error": call.error, **part.attrs}
    text = {} if part.text is None else {"text": part.text}
    if part.type == "steer":
        named = {"message_id": part.attrs["message_id"]} if "message_id" in part.attrs else {}
        return {"type": "steering", **named, **text, **part.attrs}
    return {**({} if part.type is None else {"type": part.type}), **text, **part.attrs}


def blocks_of(node: Any) -> list[dict[str, Any]]:
    """The parts of a reply as the clients' frames carry them (``blocks``). They
    are the stored ones, which have that form: a reader must not change them."""
    return [block for block in _stored(node, "blocks") if isinstance(block, dict)]


def call_states_of(node: Any) -> list[dict[str, str] | None]:
    """For each of :func:`blocks_of` the state of its call as the record tells it (``call_state.state_of_call``).
    Empty for a reply of which only the blocks are known."""
    source = _recorded(node)
    return source.call_states() if source is not None else _holder(node).get("call_states") or []


def written_form(row: Mapping[str, Any]) -> dict[str, Any]:
    """What a message records beside its text, as it is written. A finished Goal
    keeps a digest of it, which still has to match years later, and the mesh
    copies the list of calls."""
    return {"extra": row.get("extra"), "tool_calls": row.get("tool_calls")}


def run_blocks_of(node: Any) -> list[dict[str, Any]] | None:
    """:func:`blocks_of` a reply a Program's run recorded, which its call tree
    shows. None for a reply of the chat: its parts travel with the transcript."""
    return _holder(node).get("blocks") if isinstance(_holder(node).get("blocks"), list) else None


# Calls

def _recorded_call(block: Mapping[str, Any], state: Mapping[str, str] | None = None) -> CallView:
    """A call as its reply recorded it, which is what the model saw of it."""
    sent, read = block.get("input"), block.get("result")
    return CallView(block.get("tool_call_id"), block.get("tool"), sent, read, sent, read,
                    (state or state_of_block(block))["state"], bool(block.get("is_error")))


def _is_call(node: Any) -> bool:
    return node.get("role") == "tool" if isinstance(node, Mapping) else getattr(node, "role", None) == ROLE_CODE


def calls_of(node: Any) -> list[CallView]:
    """The calls of a reply in order, or the one call a call's own node records."""
    if not _is_call(node):
        calls = [part.call for part in parts_of(node) if part.call is not None]
        return calls or [_recorded_call(call) for call in _stored(node, "tool_calls") if isinstance(call, Mapping)]
    facts = _holder(node)
    error = bool(facts.get("is_error"))
    status = state_of_call(state_of(facts.get("status")), facts.get("outcome"), error)["state"]
    if isinstance(node, Mapping):
        # The row is the call as the model made it and read it.
        use = _tool_use(node)
        sent, read = use.get("arguments"), node.get("content")
        return [CallView(use.get("tool_call_id") or node.get("tool_call_id"), use.get("name") or node.get("function"), sent, read, sent, read,
                         status, error)]
    name, sent, read = node.name, node.input, node.output
    seen = facts.get(MODEL_CALL)
    if isinstance(seen, Mapping):
        name, sent, read = seen.get("name") or name, seen.get("input", sent), None
    if (as_read := call_as_read(node)) is not None:
        name, sent, read = as_read
    return [CallView(facts.get("tool_call_id"), name, node.input, node.output, sent, read, status, error)]


def _tool_use(row: Mapping[str, Any]) -> Mapping[str, Any]:
    use = extra_of(row).get("tool_use")
    return use if isinstance(use, Mapping) else {}


def call_of(node: Any) -> CallView:
    """The call a call's own node or row records."""
    return calls_of(node)[0]


def call_id_of(node: Any) -> str | None:
    """The id the model gave the call a node or row records; None for any other."""
    return call_of(node).id if _is_call(node) else None


def caller_of(row: Mapping[str, Any]) -> str | None:
    """What a row was called from; an old call's row names it only inside ``extra``."""
    caller = row.get("caller")
    if caller or not _is_call(row):
        return caller or None
    if isinstance(row, UnreadDict) and row.unread("extra") and not row.source.extra_names_caller():
        return None
    return _tool_use(row).get("caller") or None


def arguments_of(sent: Any) -> dict[str, Any]:
    """A call's input as the arguments the model named; empty when it is no object.

    A tool's node keeps the JSON text the turn sent. Parsing it gives back the
    same keys in the same order, so they serialize to the same bytes.
    """
    if isinstance(sent, str) and sent.strip():
        try:
            sent = json.loads(sent)
        except (TypeError, ValueError):
            return {}
    return sent if isinstance(sent, dict) else {}


def input_text(sent: Any) -> str:
    """A call's input as one text, for a card or a line; empty when it had none."""
    if sent is None or isinstance(sent, str):
        return sent or ""
    try:
        return json.dumps(sent, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        return str(sent)


# Facts

def fact_of(node: Any, key: str) -> Any:
    """What a message records beside its content (``stream_seq``,
    ``attachments``, ``text_elements``, ...), whichever place keeps it."""
    value = extra_of(node).get(key) if _names(node, key) else None
    return value if value is not None else _holder(node).get(key)


def attach_of(node: Any) -> dict[str, Any] | None:
    """The facts of a sub-agent's card, or None for a node that has none. The
    node's own ``attach`` is the record; an old card has it inside ``extra``."""
    attach = _holder(node).get("attach")
    if not isinstance(attach, dict) and _names(node, "attach"):
        attach = extra_of(node).get("attach")
    return attach if isinstance(attach, dict) else None


__all__ = [
    "CallView", "Part", "arguments_of", "attach_of", "block_of", "blocks_of", "call_id_of", "call_of", "call_states_of", "caller_of", "calls_of",
    "extra_of", "extra_text", "fact_of", "input_text", "parsed_once", "parts_of", "responses_of", "run_blocks_of",
    "written_form",
]
