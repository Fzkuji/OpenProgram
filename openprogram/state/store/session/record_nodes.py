"""Writing a node (``Call``) and its changes into the record of its conversation.

The other direction of ``record_form.py``, which describes the forms. Every
function takes the write it is part of: a node, its parts and the call a part
names are one fact.
"""
from __future__ import annotations

import json
from collections.abc import Iterable, Mapping
from typing import Any

from openprogram.state.store.record import reading
from openprogram.state.store.record.nodes import NewPart
from openprogram.state.store.record.nodes import Part as StoredPart
from openprogram.state.store.record.packing import dumps, pack
from openprogram.state.store.record.schema import (
    INPUT, NODE_COLUMNS, OPEN, OUTPUT, ROLES, SEEN_INPUT, SEEN_OUTPUT)
from openprogram.state.store.record.write import Write

from .nodes import MODEL_CALL, ROLE_CODE, ROLE_LLM, Call
from .record_form import READS, SUMMARY, TURN_FACTS, UNSEEN, attachment_markers, said_of, state_of, text_of

#: Where a node waits for one that is written later: ``waiting/<id>`` → the numbers of those that name it.
WAITING = "waiting"
#: The kind of an operation that deleted messages, and what its key begins with.
DELETION = "deletion"
ROOT = "ROOT"
_COLUMN = {name: at for at, name in enumerate(NODE_COLUMNS)}
_WRITTEN_TEXT = frozenset({"text", "thinking"})
_CALL_KEYS = ("tool", "tool_call_id", "input", "result", "is_error")
#: What a reply shows of a call that is over, as the state of the call's node.
_OUTCOMES = {"cancelled": "stopped", "not_started": "stopped", "interrupted": "interrupted", "unknown": "interrupted"}


def milliseconds(seconds: Any) -> int | None:
    return None if seconds is None else round(float(seconds) * 1000)


def same(one: Any, other: Any) -> bool:
    """Whether two values are the same once stored."""
    if one is other or (type(one) is type(other) and one == other):
        return True
    return type(one) is not str and type(other) is not str and dumps(one) == dumps(other)


def named_call(reply_id: str, tool_call_id: str, nth: int = 1) -> str:
    """The id of the node of a tool's call, before that node is written and after.

    ``nth``: some providers give the calls of every response the same ids, so
    one reply can have several calls of one name.
    """
    return f"{reply_id}_t_{tool_call_id}" + (f"~{nth}" if nth > 1 else "")


def calls_named(w: Write, reply_id: str, tool_call_id: str) -> list[int]:
    """The nodes of the calls of a reply with this id, in the order they were made."""
    found: list[int] = []
    while (n := w.find(named_call(reply_id, tool_call_id, len(found) + 1))) is not None:
        found.append(n)
    return found


# Metadata


class _Facts:
    """The ``metadata`` of a node, or a change of it, sorted by where the record keeps it."""

    __slots__ = ("attrs", "form", "blocks", "seen", "covers", "summary", "state")

    def __init__(self, w: Write, role: str, metadata: Mapping[str, Any]) -> None:
        self.attrs: dict[str, Any] = {}             # None removes a key
        self.form: dict[str, Any] = {}
        self.blocks: list[dict[str, Any]] | None = None
        self.seen: dict[int, Any] | None = None     # the model's side of a call
        self.covers: tuple[int, int] | None = None
        self.summary = False
        self.state: str | None = None
        for key, value in metadata.items():
            if key == "extra":
                self._take_extra(role, value)
            elif key == "blocks" and role == ROLE_LLM and isinstance(value, list):
                self.blocks = [block for block in value if isinstance(block, dict)]
                self.form["top"] = True
            elif key == MODEL_CALL and isinstance(value, Mapping):
                self.form.update(seen=[which for which in ("name", "input", "result") if which in value],
                                 seen_name=value.get("name"))
                self.seen = {SEEN_INPUT: value.get("input"), SEEN_OUTPUT: value.get("result")}
            elif key == "covers_ids" and value:
                for id in [value] if isinstance(value, str) else value:
                    if (n := w.find(id)) is not None:
                        w.require_content(n)    # purged while the summary was written from it
                self.summary, self.covers = True, _range(w, value)
                if self.covers is None:
                    self.attrs[key] = value     # the messages are no one stretch of a chain here
            else:
                self.attrs[key] = value
        if "status" in metadata:
            word = metadata["status"]
            self.state = state_of(word)
            if word == self.state != "done":
                self.attrs["status"] = None         # the node's own state says it

    def _take_extra(self, role: str, value: Any) -> None:
        held = value
        if isinstance(value, str) and value:
            try:
                held = json.loads(value)
            except ValueError:
                held = value
        if not isinstance(held, dict):
            self.attrs["extra"] = held or None
            if role == ROLE_LLM:
                self.blocks = []
            return
        usual = dict if role == ROLE_CODE else str
        self.form["extra_as"] = None if isinstance(value, usual) else "text" if isinstance(value, str) else "dict"
        held = dict(held)
        if role == ROLE_LLM:
            blocks = held.pop("blocks", None)
            self.blocks = [block for block in blocks if isinstance(block, dict)] if isinstance(blocks, list) else []
            self.form["top"] = None
            shown = {block.get("tool_call_id") for block in self.blocks if block.get("type") == "tool"}
            calls = held.get("tool_calls")
            if isinstance(calls, list) and all(
                    isinstance(call, dict) and (call.get("tool_call_id") or call.get("id")) in shown for call in calls):
                del held["tool_calls"]      # each of them is a part
        self.attrs["extra"] = held


def _range(w: Write, covers: Any) -> tuple[int, int] | None:
    """The first and last of the messages a summary covers, when they are one stretch of a chain here."""
    ids = [covers] if isinstance(covers, str) else list(covers) if isinstance(covers, (list, tuple)) else []
    if not ids:
        return None
    numbers = [w.find(id) for id in ids]
    if None in numbers:
        return None
    first, last = numbers[0], numbers[-1]
    return (first, last) if reading.covers(w._db, first, last) == numbers else None  # type: ignore[arg-type,return-value]


# A new node


def add_node(w: Write, node: Call) -> int:
    """Write a node nobody has written; its number. The caller has asked for its id.

    An edge to a node that is not here is kept by its id, and led there when
    that one is written.
    """
    role = node.role if node.role in ROLES else "code"
    facts = _Facts(w, role, node.metadata or {})
    form: dict[str, Any] = {key: value for key, value in facts.form.items() if value is not None}
    if role != node.role:
        form["role"] = node.role
    named_caller = facts.attrs.pop("caller", None)      # a message of a client names it beside its text
    predecessor, caller, to = _edges(w, node, node.predecessor, node.caller or named_caller)
    if facts.covers is not None:
        predecessor = None
        before = w.sql("SELECT p.id FROM node n JOIN node p ON p.n=n.predecessor WHERE n.n=?", (facts.covers[0],)).fetchone()
        if (node.predecessor or None) != (before and before[0]):
            to["predecessor"] = node.predecessor
        else:
            to.pop("predecessor", None)
        facts.attrs.update(first=facts.covers[0], last=facts.covers[1])
    if to:
        form["to"] = to
    state = facts.state or "done"
    said = _waits_as_announced(w, node, caller) if role == ROLE_CODE else None
    turn_facts: dict[str, Any] = {}
    if said is not None:
        n = said
        turn_facts = {key: value for key, value in _attrs(w, n).items() if key in TURN_FACTS}
        *held, called = w.sql("SELECT id, predecessor, caller, name FROM node WHERE n=?", (n,)).fetchone()
        if called and called != node.name and not form.get("seen_name"):
            # The model called one tool, which runs this one (``program``). What it sent goes with the name it gave, also
            # when a turn that goes on makes the call again. A reply that does not name the tool says nothing else than
            # the call itself.
            if "seen_name" not in form:
                form["seen"] = ["name", *(which for which in form.get("seen") or () if which != "name")]
            form["seen_name"] = called
        if turn_facts and held == [node.id, predecessor, caller]:
            # The call was made when its response said so, and no column with an index changes.
            w.sql("UPDATE node SET name=?, attrs=NULL WHERE n=?", (node.name or None, n))
        else:
            _replace(w, n, id=node.id, predecessor=predecessor, caller=caller, kind=None, name=node.name or None,
                     created=milliseconds(node.created_at), depth=1 if predecessor is None else w._depth_of(predecessor) + 1, attrs=None)
    else:
        n = w.node(node.id, role, predecessor=predecessor, caller=caller, name=node.name or None,
                   kind=SUMMARY if facts.covers is not None else None, status=state,
                   attrs={"first": facts.covers[0], "last": facts.covers[1]} if facts.covers is not None else None,
                   created=milliseconds(node.created_at))
    if facts.summary and facts.covers is None:
        _replace(w, n, kind=SUMMARY)
    for key in ("predecessor", "caller"):
        if (target := to.get(key)) and target != ROOT:
            w.change(WAITING, target, lambda found: sorted({*(found or []), n}))
    if role == ROLE_CODE:
        bodies = {INPUT: node.input, OUTPUT: node.output, **(facts.seen or {})}
        if said is not None:
            _keep_as_seen(w, n, bodies)
        _set_bodies(w, n, bodies)
    else:
        _set_bodies(w, n, {INPUT: node.input})
        if facts.blocks:
            set_blocks(w, n, node.id, 0, facts.blocks, growing=state in OPEN)
        elif role == ROLE_LLM:
            form["plain"] = True
        _set_said(w, n, role, node.output, form)
    if node.reads:
        _set_bodies(w, n, {READS: list(node.reads)})
    attrs = {**turn_facts, **{key: value for key, value in facts.attrs.items() if value is not None}}
    if form:
        attrs["form"] = form
    # The time of a summary is its place among the messages; it says itself when it was written.
    ended = facts.attrs.get("compacted_at") if facts.summary else None
    w.set(n, status=state, ended=milliseconds(ended or node.created_at), attrs=attrs or None)
    if state not in OPEN:
        end_node(w, n)
    _lead_here(w, n, node.id)
    return n


def _edges(w: Write, node: Call, predecessor: str | None, caller: str | None,
           ) -> tuple[int | None, int | None, dict[str, str]]:
    """The numbers its edges lead to, and by id those that lead to no node here."""
    found: dict[str, int | None] = {}
    to: dict[str, str] = {}
    for key, id in (("predecessor", predecessor), ("caller", caller)):
        found[key] = w.find(id) if id and id != ROOT and id != node.id else None
        if id and found[key] is None:
            to[key] = id
    return found["predecessor"], found["caller"], to


def _lead_here(w: Write, n: int, id: str) -> None:
    """Give the nodes that named this one before it was written their edge."""
    for waiting in w.get(WAITING, id) or ():
        form = _attrs(w, waiting).get("form") or {}
        led = {key: n for key, target in (form.get("to") or {}).items() if target == id}
        if led:
            set_edges(w, waiting, led, {key: None for key in led})
    if w.get(WAITING, id) is not None:
        w.put(WAITING, id, None)


def set_edges(w: Write, n: int, to_numbers: Mapping[str, int | None], to_ids: Mapping[str, str | None]) -> None:
    """Lead the edges of a node elsewhere. Its place on its chain, and that of all behind it, follows.

    A chain of the record ends. An edge that would lead back to the node is kept by its id.
    """
    changed: dict[str, Any] = dict(to_numbers)
    if "predecessor" in changed:
        before = changed["predecessor"]
        if before is not None and _comes_after(w, before, n):
            to_ids = {**to_ids, "predecessor": w.sql("SELECT id FROM node WHERE n=?", (before,)).fetchone()[0]}
            changed["predecessor"] = before = None
        changed["depth"] = 1 if before is None else w._depth_of(before) + 1
    _replace(w, n, **changed)
    attrs = _attrs(w, n)
    form = dict(attrs.get("form") or {})
    to = {key: value for key, value in {**(form.get("to") or {}), **to_ids}.items() if value is not None}
    form = {**{key: value for key, value in form.items() if key != "to"}, **({"to": to} if to else {})}
    w.set(n, attrs={"form": form or None})
    behind = [n]
    while "depth" in changed and behind:
        at = behind.pop()
        depth = w._depth_of(at) + 1
        for kid, had in w.sql("SELECT n, depth FROM node WHERE predecessor=?", (at,)).fetchall():
            if had != depth:
                _replace(w, kid, depth=depth)
                behind.append(kid)


def _comes_after(w: Write, at: int | None, n: int) -> bool:
    """Whether node ``at`` is ``n`` or follows it."""
    depth = w._depth_of(n)
    while at is not None and at != n:
        at, its = w.sql("SELECT predecessor, depth FROM node WHERE n=?", (at,)).fetchone()
        if its <= depth:
            return False
    return at == n


def _replace(w: Write, n: int, **columns: Any) -> None:
    """Write the row of a node anew under its number: identity and edges have no other way to change."""
    row = list(w.sql(f"SELECT {reading.NODE} FROM node WHERE n=?", (n,)).fetchone())
    for name, value in columns.items():
        row[_COLUMN[name]] = value
    row[_COLUMN["changed"]] = w.stamp
    w.sql("DELETE FROM node WHERE n=?", (n,))
    w.rows("node", [tuple(row)])


def _attrs(w: Write, n: int) -> dict[str, Any]:
    row = w.sql("SELECT attrs FROM node WHERE n=?", (n,)).fetchone()
    return (reading.json_cell(row[0]) if row is not None else None) or {}


# Its content


def _set_bodies(w: Write, n: int, values: Mapping[int, Any]) -> None:
    """Make these sides hold these values; ``None`` is no body."""
    held = {side for side, in w.sql(
        "SELECT id - ?1 FROM body WHERE id BETWEEN ?1 AND ?1 + 15", (n * 16,))}
    present = reading.bodies(w._db, w.database.files, n) if held & values.keys() else {}
    gone = {side: None for side in values.keys() & held if values[side] is None or not same(present[side], values[side])}
    if gone:
        w.correct(n, bodies=gone, revised=True)
    for side, value in values.items():
        if value is not None and (side not in held or side in gone):
            w.body(n, side, value)


def _keep_as_seen(w: Write, n: int, bodies: dict[int, Any]) -> None:
    """The reply said what a call was given and what it gave back before the call's node did.
    Where that is something else, it is what the model sent and read."""
    present = reading.bodies(w._db, w.database.files, n)
    for own, seen in ((INPUT, SEEN_INPUT), (OUTPUT, SEEN_OUTPUT)):
        if bodies.get(seen) is None and own in present and not same(present[own], bodies.get(own)):
            bodies[seen] = present[own]


def _parts(w: Write, n: int, *, after: int | None = None, with_bodies: bool = False) -> list[StoredPart]:
    node = reading.node_by_n(w._db, n)
    assert node is not None
    return reading.parts(w._db, w.database.files, node, after=after, with_bodies=with_bodies)


def _set_said(w: Write, n: int, role: str, output: Any, form: dict[str, Any]) -> None:
    """The text of a message: its parts say it, and a body only what they do not."""
    form.pop("unsaid", None)
    if role == ROLE_LLM and "plain" not in form:
        beside = None if output is None or output == text_of(_parts(w, n)) else output
        _set_bodies(w, n, {OUTPUT: beside})
        return
    is_text = isinstance(output, str)
    present = _parts(w, n)
    if output is None:
        form["unsaid"] = True
    if [(part.type, part.text) for part in present] != ([("text", output)] if is_text and output else []):
        if present:
            w.correct(n, parts={part.idx: None for part in present}, revised=True)
        if is_text and output:
            w.part(n, "text", output)
    elif present and present[0].open:
        w.close_part(n, 0)
    _set_bodies(w, n, {OUTPUT: None if is_text else output})


def set_blocks(w: Write, n: int, id: str, start: int, blocks: list[dict[str, Any]], *, growing: bool,
               frame: int | None = None) -> None:
    """Make the parts of a reply from its block number ``start`` on these blocks.

    A block is a part that a client is shown, so the parts between them that
    are for the model alone stay where they are. What is stored and stays the
    same is not touched. While the reply is ``growing``, its last text stays
    open for the pieces to come, and the ones before it are finished: a
    search finds them from now on.
    """
    first = _idx_of(w, n, start)
    if (any("round_start" in block or "runtime_notes" in block for block in blocks)
            and w.sql("SELECT 1 FROM part WHERE node=? AND type='round' LIMIT 1", (n,)).fetchone()):
        # Its responses and mid-turn runtime notes are told apart by their ``round``/``note`` parts.
        blocks = [{key: value for key, value in block.items() if key not in ("round_start", "runtime_notes")}
                  for block in blocks]
    _set_parts(w, n, id, _parts(w, n, after=first - 1, with_bodies=True), blocks, growing=growing, frame=frame)
    if blocks:
        _close_before(w, n, first)


def _set_parts(w: Write, n: int, id: str, present: list[StoredPart], blocks: list[dict[str, Any]], *,
               growing: bool = False, frame: int | None = None, made: bool = False) -> None:
    """Make ``present``, the last parts of a reply, these blocks. ``made``: its calls are new ones the model made."""
    shown = [part for part in present if part.type not in UNSEEN]
    left = shown[len(blocks):]
    while growing and left and left[-1].type == "steer":
        left.pop()      # it was recorded before the reply's own writer heard of it
    replaced: dict[int, NewPart | None] = {part.idx: None for part in left}
    added: list[tuple[NewPart, bool]] = []
    for at, block in enumerate(blocks):
        old = shown[at] if at < len(shown) else None
        new = _part_of(w, n, id, block, old, made=made)
        opens = (growing and at == len(blocks) - 1 and new.type in _WRITTEN_TEXT
                 and (old is None or old is present[-1]))
        if old is not None and _is(old, new):
            if old.open and not opens:
                w.close_part(n, old.idx)
        elif old is None or opens:
            if old is not None:
                replaced[old.idx] = None
            added.append((new, opens))
        elif _is(old, new, but_attrs=True) and not old.open:
            _put_attrs(w, n, old.idx, new.attrs)
        else:
            replaced[old.idx] = new
    if replaced:
        w.correct(n, parts=replaced, revised=True)
    for new, opens in added:
        if opens:
            idx = w.open_part(n, new.type, attrs=new.attrs)
            if new.text:
                w.add_text(n, idx, new.text, _next_frame(w, n, idx, frame))  # type: ignore[arg-type]
        else:
            w._add_part(n, new.type, *_cell(w, n, new), new.attrs)


def _close_before(w: Write, n: int, first: int) -> None:
    for idx, in w.sql("SELECT idx FROM part WHERE node=? AND idx<? AND form='open'", (n, first)).fetchall():
        w.close_part(n, idx)


def _idx_of(w: Write, n: int, block: int) -> int:
    """The number of the part that is block ``block`` of a reply; the next free one when it has fewer."""
    row = w.sql(f"SELECT idx FROM part WHERE node=? AND type NOT IN {UNSEEN} ORDER BY idx LIMIT 1 OFFSET ?", (n, block)).fetchone()
    return row[0] if row is not None else w.sql("SELECT coalesce(max(idx) + 1, 0) FROM part WHERE node=?", (n,)).fetchone()[0]


def _put_attrs(w: Write, n: int, idx: int, attrs: Mapping[str, Any] | None) -> None:
    """Say something else beside a part whose content stays: no text is removed by that."""
    row = w.sql("SELECT type, form, ref, text FROM part WHERE node=? AND idx=?", (n, idx)).fetchone()
    w.sql("DELETE FROM part WHERE node=? AND idx=?", (n, idx))
    w.rows("part", [(n, idx, *row, pack(dumps(attrs)) if attrs else None)])
    w._touched.add(n)
    w.note_replaced(n, idx)


def _cell(w: Write, n: int, new: NewPart) -> tuple[str | None, int | None, Any]:
    if new.text is None:
        return None, new.ref, None
    packed = w._packed(n, new.text)
    return packed.form, new.ref, packed.data


def _is(old: StoredPart, new: NewPart, *, but_attrs: bool = False) -> bool:
    return (old.type == new.type and (old.node.n if old.node is not None else None) == new.ref
            and (new.type in ("call", "steer") or (old.text or "") == (new.text or ""))
            and (but_attrs or same(old.attrs, new.attrs or {})))


def _next_frame(w: Write, n: int, idx: int, frame: int | None) -> int:
    last = w.sql("SELECT max(frame) FROM stream WHERE node=? AND idx=?", (n, idx)).fetchone()[0]
    return max(frame or 0, 0 if last is None else last + 1)


def add_piece(w: Write, n: int, text: str, frame: int | None) -> bool:
    """One more piece of a reply's text at the end of its last block. False when that is no text."""
    row = w.sql(f"SELECT idx, type, form FROM part WHERE node=? AND type NOT IN {UNSEEN} ORDER BY idx DESC LIMIT 1", (n,)).fetchone()
    if row is None or row[1] not in _WRITTEN_TEXT:
        return False
    idx = row[0]
    if row[2] != "open":
        # The model goes on with a text another one was begun after.
        part = _parts(w, n, after=idx - 1)[0]
        w.sql("DELETE FROM part WHERE node=? AND idx=?", (n, idx))
        w.rows("part", [(n, idx, part.type, "open", None, None, pack(dumps(part.attrs)) if part.attrs else None)])
        w.note_replaced(n, idx)
        if part.text:
            w.add_text(n, idx, part.text, 0)
    w.add_text(n, idx, text, _next_frame(w, n, idx, frame))
    return True


def _part_of(w: Write, n: int, id: str, block: dict[str, Any], old: StoredPart | None = None, *, made: bool = False) -> NewPart:
    kind = block.get("type")
    text = block.get("text")
    attrs = {key: value for key, value in block.items() if key not in ("type", "text") and value is not None}
    if kind == "tool" and block.get("tool_call_id"):
        return _call_part(w, n, id, block, old, made=made)
    if kind == "steering":
        message = w.find(block["message_id"]) if block.get("message_id") else None
        if message is None:
            return NewPart("x.steering", text, None, attrs)
        said = "".join(part.text or "" for part in _parts(w, message) if part.type == "text")
        attrs.pop("message_id")
        if text is not None and text != said:
            attrs["text"] = text
        return NewPart("steer", None, message, attrs)
    if kind == "tool":
        kind = "x.tool"     # the provider ran it and gave it no id
    elif kind in ("call", "steer", "round", "view", "file", "note") or not kind:
        kind = f"x.{kind or 'none'}"
    return NewPart(kind, text if text is None or isinstance(text, str) else dumps(text), None, attrs)


# The calls of a reply


def _call_part(w: Write, n: int, id: str, block: dict[str, Any], old: StoredPart | None, *, made: bool) -> NewPart:
    """The part of a call: the call's node holds what it says, the part only where it says something else."""
    call = _node_of_call(w, n, id, block, old, made=made)
    probe = StoredPart(0, "call", None, {}, node=reading.node_by_n(w._db, call))
    assert probe.node is not None
    probe.node.bodies = reading.bodies(w._db, w.database.files, call)
    form = probe.node.attrs.get("form") or {}
    result = block.get("result")
    if result is not None and not same(probe.node.seen_output, result):
        side = OUTPUT if "announced" in form else SEEN_OUTPUT
        if "announced" in form or (OUTPUT not in probe.node.bodies and "result" not in (form.get("seen") or ())):
            _set_bodies(w, call, {side: result})
            probe.node.bodies[side] = result
    if "announced" in form:
        given = block.get("input")
        if not same(probe.node.bodies.get(INPUT), given):
            _set_bodies(w, call, {INPUT: given})
            probe.node.bodies[INPUT] = given
        if (over := _state_shown(block)) is not None and probe.node.status != over:
            w.set(call, status=over, attrs={"is_error": bool(block.get("is_error")) or None})
            probe.node.attrs["is_error"] = bool(block.get("is_error"))
    said = said_of(probe)
    attrs = {key: value for key, value in block.items()
             if key not in ("type", *_CALL_KEYS) and value is not None}
    for key in _CALL_KEYS:
        value = block.get(key)
        if key == "is_error":
            value = bool(value)
        if key in block and not same(said[key], value):
            attrs[key] = value
    return NewPart("call", None, call, attrs)


def _state_shown(block: Mapping[str, Any]) -> str | None:
    """The state of a call whose reply says it is over."""
    if isinstance(outcome := block.get("outcome"), str) and outcome in _OUTCOMES:
        return _OUTCOMES[outcome]
    if block.get("result") is None and block.get("outcome") is None and block.get("provider_executed") is not True:
        return "failed" if block.get("is_error") else None
    return "failed" if block.get("is_error") else "done"


def _node_of_call(w: Write, n: int, id: str, block: Mapping[str, Any], old: StoredPart | None, *, made: bool) -> int:
    """The node of a call a reply names. One is made when the call's own is not written yet."""
    named = str(block["tool_call_id"])
    if old is not None and old.node is not None and old.type == "call" and old.node.attrs.get("tool_call_id") == named:
        return old.node.n
    there = calls_named(w, id, named)
    if there and not made:
        return there[-1]
    if not made:
        for call, attrs in w.sql("SELECT n, attrs FROM node WHERE caller=? AND role='code' AND id NOT GLOB ? "
                                 "AND attrs IS NOT NULL ORDER BY n DESC", (n, _escaped(id) + "_t_*")):
            if (reading.json_cell(attrs) or {}).get("tool_call_id") == named:
                return call
    call = w.node(named_call(id, named, len(there) + 1), "code", caller=n, name=block.get("tool") or None,
                  status="pending" if made and not block.get("provider_executed") else "running",
                  attrs={"tool_call_id": named, "form": {"announced": True}})
    if block.get("input") is not None:
        w.body(call, INPUT, block["input"])
    return call


def _escaped(id: str) -> str:
    return "".join(f"[{character}]" if character in "*?[" else character for character in id)


def _waits_as_announced(w: Write, node: Call, caller: int | None) -> int | None:
    """The number under which a reply already named this call."""
    by_id = w.find(node.id)     # it says which of several calls with one name it is, or its row does not say its name
    named = (node.metadata or {}).get("tool_call_id")
    others = calls_named(w, node.caller, str(named)) if named and caller is not None else []
    return next((n for n in ([by_id] if by_id is not None else []) + others
                 if "announced" in (_attrs(w, n).get("form") or {})), None)



def end_node(w: Write, n: int) -> None:
    """A node is over: no text of it is open, and a call only it named does not go on. One that had not begun
    did not run."""
    for idx, in w.sql("SELECT idx FROM part WHERE node=? AND form='open'", (n,)).fetchall():
        w.close_part(n, idx)
    for call, status, raw in w.sql("SELECT n, status, attrs FROM node INDEXED BY node_open WHERE ended IS NULL AND caller=?",
                                   (n,)).fetchall():
        attrs = reading.json_cell(raw) or {}
        if "announced" not in (attrs.get("form") or {}):
            continue
        if status == "pending" or (status == "suspended" and attrs.get("waits_for")):
            w.set(call, status="stopped", attrs={"outcome": "not_started"})
        else:
            w.set(call, status="interrupted")


# Changes


def change_node(w: Write, n: int, fields: Mapping[str, Any], metadata: Mapping[str, Any]) -> None:
    """Set fields of a node and merge ``metadata`` into its own."""
    id, role, state, raw = w.sql("SELECT id, role, status, attrs FROM node WHERE n=?", (n,)).fetchone()
    had: dict[str, Any] = reading.json_cell(raw) or {}
    form = dict(had.get("form") or {})
    facts = _Facts(w, role, metadata)
    for key, value in facts.form.items():
        form.pop(key, None) if value is None else form.__setitem__(key, value)
    attrs = dict(facts.attrs)
    to_state = facts.state or state
    growing = to_state in OPEN
    if facts.summary:
        _replace(w, n, kind=SUMMARY)
        attrs.update(covers_ids=None, first=facts.covers[0], last=facts.covers[1]) if facts.covers else attrs.update(
            first=None, last=None)
    if facts.seen is not None:
        _set_bodies(w, n, facts.seen)
    if facts.blocks is not None:
        said = reading.bodies(w._db, w.database.files, n).get(OUTPUT)
        if said is None and "output" not in fields and "unsaid" not in form:
            said = text_of(_parts(w, n))
        if facts.blocks:
            form.pop("plain", None)
            set_blocks(w, n, id, 0, facts.blocks, growing=growing)
        elif "plain" not in form:
            set_blocks(w, n, id, 0, [], growing=growing)
            form["plain"] = True
        if "output" not in fields:
            _set_said(w, n, role, said, form)
    if "output" in fields:
        if role == ROLE_CODE:
            _set_bodies(w, n, {OUTPUT: fields["output"]})
            _drop_same_seen(w, n, form)
        else:
            _set_said(w, n, role, fields["output"], form)
    elif state in OPEN and to_state not in OPEN and role == ROLE_LLM:
        # Cut off: a file the model named in its text is none the turn attached (``RecordSource._output``).
        said = text_of(_parts(w, n))
        if said != (named := attachment_markers.markers_as_names(said)):
            _set_said(w, n, role, named, form)
    if "input" in fields:
        _set_bodies(w, n, {INPUT: fields["input"]})
    if "reads" in fields:
        _set_bodies(w, n, {READS: list(fields["reads"] or []) or None})
    replaced: dict[str, Any] = {}
    if "created_at" in fields:
        replaced["created"] = milliseconds(fields["created_at"])
    if "role" in fields and fields["role"] != form.get("role", role):
        replaced["role"] = fields["role"] if fields["role"] in ROLES else "code"
        form.pop("role", None)
        if fields["role"] not in ROLES:
            form["role"] = fields["role"]
    if replaced:
        _replace(w, n, **replaced)
    if form != (had.get("form") or {}):
        attrs["form"] = form or None
    w.set(n, name=fields.get("name"), status=to_state if to_state != state else None, attrs=attrs or None)
    if to_state not in OPEN:
        end_node(w, n)
    if "predecessor" in fields or "caller" in fields:
        node = Call(id=id)
        before, called, to = _edges(w, node, fields.get("predecessor"), fields.get("caller"))
        numbers = {key: number for key, number in (("predecessor", before), ("caller", called)) if key in fields}
        set_edges(w, n, numbers, {key: to.get(key) for key in numbers})
        for target in to.values():
            if target != ROOT:
                w.change(WAITING, target, lambda found: sorted({*(found or []), n}))


def _drop_same_seen(w: Write, n: int, form: Mapping[str, Any]) -> None:
    """What the reply said of a result before the call's node had it is stored once."""
    if "result" in (form.get("seen") or ()):
        return
    bodies = reading.bodies(w._db, w.database.files, n)
    if SEEN_OUTPUT in bodies and same(bodies[SEEN_OUTPUT], bodies.get(OUTPUT)):
        _set_bodies(w, n, {SEEN_OUTPUT: None})


def grow_node(w: Write, n: int, change: Mapping[str, Any], fields: Mapping[str, Any]) -> None:
    """What a running reply added: ``text`` to its last block, new ``blocks`` ``from`` one on, or its plain text."""
    id, role, raw = w.sql("SELECT id, role, attrs FROM node WHERE n=?", (n,)).fetchone()
    had: dict[str, Any] = reading.json_cell(raw) or {}
    form = had.get("form") or {}
    frame = change.get("stream_seq")
    piece, start = change.get("text"), change.get("from")
    if isinstance(piece, (list, tuple)) and len(piece) == 2 and piece[1]:
        add_piece(w, n, str(piece[1]), frame)
    if isinstance(start, int) and start >= 0:
        blocks = [block for block in change.get("blocks") or [] if isinstance(block, dict)]
        if blocks or start:
            form = in_parts(w, n, form)
        set_blocks(w, n, id, start, blocks, growing=True, frame=frame)
    if "plain" in form:
        _grow_plain(w, n, change, fields, frame)
    extra = had.get("extra") if isinstance(had.get("extra"), dict) else {}
    if frame is not None and ("stream_seq" not in extra or start is not None):
        w.set(n, attrs={"extra": {**extra, "stream_seq": frame}})


def in_parts(w: Write, n: int, form: Mapping[str, Any] | None = None) -> Mapping[str, Any]:
    """From now on the parts of a reply say what it is, and no longer its text alone. Its ``form``."""
    form = (_attrs(w, n).get("form") or {}) if form is None else form
    if "plain" in form:
        if parts := _parts(w, n):
            w.correct(n, parts={part.idx: None for part in parts}, revised=True)
        form = {key: value for key, value in form.items() if key != "plain"}
        w.set(n, attrs={"form": form or None})
    return form


def _grow_plain(w: Write, n: int, change: Mapping[str, Any], fields: Mapping[str, Any], frame: int | None) -> None:
    whole = change.get("output", fields.get("output"))
    tail = change.get("output_tail")
    if tail:
        if not w.sql("SELECT 1 FROM part WHERE node=? AND idx=0", (n,)).fetchone():
            w.open_part(n, "text")
        add_piece(w, n, str(tail), frame)
    elif isinstance(whole, str) and whole and whole != text_of(_parts(w, n)):
        w.correct(n, parts={0: None}, revised=True)
        w.open_part(n, "text")
        add_piece(w, n, whole, frame)


def withdraw(w: Write, numbers: Iterable[int], *, back: bool = False) -> None:
    """Take nodes out at the owner's word, or bring them ``back``. Nothing of them is over again by that."""
    for n in numbers:
        form = {key: value for key, value in (_attrs(w, n).get("form") or {}).items() if key != "deleted"}
        if not back:
            form["deleted"] = True
        ended = w.sql("SELECT ended FROM node WHERE n=?", (n,)).fetchone()
        w.set(n, hidden=not back, status="interrupted" if not back and ended == (None,) else None,
              attrs={"form": form or None})


def keep_from_purge(w: Write, n: int, id: str) -> None:
    """A deletion that named this node purges the others only: it was written again."""
    for key, held in reading.items(w._db, "op", f"{DELETION}:").items():
        if n in held["nodes"]:
            facts = held["facts"]
            w.put("op", key, {**held, "nodes": [other for other in held["nodes"] if other != n],
                              "facts": {**facts, "deleted": [other for other in facts["deleted"] if other != id]}})


__all__ = [
    "DELETION", "ROOT", "WAITING", "add_node", "calls_named", "change_node", "end_node", "grow_node", "in_parts", "keep_from_purge",
    "milliseconds", "named_call", "same", "set_edges", "withdraw",
]
