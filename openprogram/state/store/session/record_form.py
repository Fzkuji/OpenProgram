"""How a node (``Call``) and the fields of a conversation stand in its record.

The one place that knows both forms. Reading: :func:`call_of_row` makes a node
from a row of the table ``node``; what it was given and what came out of it stay
in the record until something asks (:class:`RecordSource`). Writing is in
``record_nodes.py``.

========================  ====================================================
``Call``                  record
========================  ====================================================
``seq``                   ``n``
``created_at``            ``created``, in whole milliseconds
``output`` of a message   its ``text`` parts; the body ``OUTPUT`` only where
or reply                  it says something else
``input``, ``output``     the bodies ``INPUT`` and ``OUTPUT``
of a call
``metadata.model_call``   ``SEEN_INPUT``, ``SEEN_OUTPUT`` and ``form.seen_name``
``metadata.extra``        the parts for its ``blocks``; the rest is ``attrs.extra``
``metadata.covers_ids``   ``first`` and ``last`` of a summary; ``attrs`` where
                          they are not one stretch of a chain
``metadata.status``       ``status``; the word itself stays in ``attrs`` where
                          the record has no such state
any other ``metadata``    ``attrs``, under the same name
========================  ====================================================

``attrs.form`` holds what only this translation needs:

* ``to``: the edges the record cannot hold, because no such node is there
  (``ROOT``, a node of another conversation, one that is written later);
* ``plain``: the reply recorded only its text, no ``blocks``;
* ``unsaid``: its text is ``None`` and not an empty one;
* ``top``: its ``blocks`` stood beside ``extra`` and not in it;
* ``extra_as``: ``dict`` where a reply's ``extra``, or ``text`` where a call's, was kept so;
* ``seen``: which of ``name``, ``input`` and ``result`` ``model_call`` has;
* ``announced``: a reply named this call, and its own node is not written yet;
* ``deleted``: the owner took this node out; what followed it follows the one before it.

docs/reference/design/runtime/session/conversation-record.html
"""
from __future__ import annotations

import sqlite3
from collections.abc import Iterable, Mapping
from typing import TYPE_CHECKING, Any

from openprogram.host._platform.lean_imports import on_use
from openprogram.state.messages.call_state import state_of_call
from openprogram.state.store.record import reading
from openprogram.state.store.record.nodes import Part as StoredPart
from openprogram.state.store.record.schema import INPUT, NODE_COLUMNS, OPEN, OUTPUT, SEEN_INPUT, SEEN_OUTPUT

from .nodes import MODEL_CALL, ROLE_CODE, ROLE_LLM, Call, stored_call
from .unread import UNREAD, UnreadDict

if TYPE_CHECKING:
    from .conversation import Conversation

# Loaded with the first text read, not with the store: the Worker needs neither to listen.
attachment_markers = on_use("openprogram.state.messages.attachment_markers")
replies = on_use("openprogram.state.messages.reply_text")

#: A side of ``body`` only the product uses: the ids of the nodes a prompt was made from.
READS = 4
#: Another one: what a turn that goes on needs of a message it was given beyond the text of the node (``record_turns.py``).
RECEIPT = 5
SUMMARY = "summary"
#: The parts of a reply no client is shown.
UNSEEN = ("round", "view", "file", "note")
#: What the node of a call keeps for the turn that made it. It says nothing of the call to anybody else.
TURN_FACTS = frozenset({"started", "resumes", "file_evidence", "failures", "loaded", "waits_for"})

#: The state a word of the product stands for. A word that is not here is no state of a node: it was done.
STATES = {**dict.fromkeys(("queued", "pending"), "pending"),
          **dict.fromkeys(("running", "streaming", "pausing", "cancelling"), "running"),
          **dict.fromkeys(("paused", "suspended", "reconciliation_required"), "suspended"),
          **dict.fromkeys(("failed", "error"), "failed"), **dict.fromkeys(("cancelled", "stopped"), "stopped"),
          "interrupted": "interrupted"}

#: Every column of ``node``, then the ids its two edges lead to, and when what came before was withdrawn.
NODE_ROW = ",".join(f"n.{column}" for column in NODE_COLUMNS) + ",p.id,c.id,p.hidden"
JOINED = "node n LEFT JOIN node p ON p.n=n.predecessor LEFT JOIN node c ON c.n=n.caller"
#: What a part says of its call where the call's node says something else.
_SAID = ("tool", "tool_call_id", "input", "result", "is_error")


def state_of(word: Any) -> str:
    return STATES.get(word, "done") if isinstance(word, str) else "done"


# Reading a node


class RecordSource:
    """What one node was given and gave, read from the record when it is asked for, and then kept."""

    __slots__ = ("conversation", "n", "id", "role", "name", "attrs", "form", "open", "changed", "_bodies", "_parts")

    def __init__(self, conversation: "Conversation", n: int, id: str, role: str, name: str, attrs: dict[str, Any],
                 form: dict[str, Any], open: bool = False, changed: int = 0) -> None:
        self.conversation, self.open, self.changed = conversation, open, changed
        self.n, self.id, self.role, self.name, self.attrs, self.form = n, id, role, name, attrs, form
        self._bodies: dict[int, Any] | None = None
        self._parts: list[StoredPart] = []

    def __deepcopy__(self, _memo: dict[int, Any]) -> "RecordSource":
        # A copy reads for itself, so it shares no value with this one.
        return RecordSource(self.conversation, self.n, self.id, self.role, self.name, self.attrs, self.form, self.open, self.changed)

    def is_read(self) -> bool:
        return self._bodies is not None

    def read(self, db: sqlite3.Connection) -> None:
        began = self.conversation.round_now()
        files = self.conversation.record.files
        parts = [] if self.role == ROLE_CODE else reading.parts(db, files, self, with_bodies=True)  # type: ignore[arg-type]
        bodies = reading.bodies(db, files, self.n)
        self._parts, self._bodies = parts, bodies
        self.conversation.was_read(self, bodies, parts, began)

    def _content(self) -> dict[int, Any]:
        if self._bodies is None:
            self.conversation.ask(self.read)
        assert self._bodies is not None
        return self._bodies

    @property
    def parts(self) -> list[StoredPart]:
        """The parts of a message or reply; none where only its text was recorded."""
        self._content()
        return [] if self.role != ROLE_LLM or "plain" in self.form else self._parts

    def value(self, name: str) -> Any:
        """A field of the node, or one of its metadata as ``metadata.<key>``."""
        if name == "input":
            return self._content().get(INPUT)
        if name == "output":
            return self._output()
        if name == "reads":
            return self._content().get(READS) or []
        key = name.removeprefix("metadata.")
        if key == "extra":
            return self._extra()
        if key == "blocks":
            return blocks_from(self.parts)
        if key == MODEL_CALL:
            bodies, seen = self._content(), self.form.get("seen") or ()
            held = {"name": self.form.get("seen_name"), "input": bodies.get(SEEN_INPUT), "result": bodies.get(SEEN_OUTPUT)}
            return {which: held[which] for which in seen}
        if key == "covers_ids":
            return self.conversation.covered(self.attrs)
        raise KeyError(name)

    def blocks(self) -> list[dict[str, Any]]:
        """The parts of a reply as the clients' frames carry them."""
        return blocks_from(self.parts)

    def call_states(self) -> list[dict[str, str] | None]:
        """For each of :meth:`blocks` the state of its call; None for one that is no call."""
        # Asked of every reply of a branch: most parts are text, of which nothing has to be found out.
        return [state_of_part(part) if part.type in ("call", "x.tool") else None
                for part in self.parts if part.type not in UNSEEN]

    def _output(self) -> Any:
        bodies = self._content()
        if self.role == ROLE_CODE or OUTPUT in bodies:
            return bodies.get(OUTPUT)
        if self.role == ROLE_LLM:
            said = text_of(self._parts)
            if self.open:
                said = attachment_markers.markers_as_names(said)   # the files of a reply are named by whoever ends it
        else:
            said = "".join(part.text or "" for part in self._parts if part.type == "text")
        return None if not said and "unsaid" in self.form else said

    def extra(self) -> dict[str, Any]:
        """``extra`` as an object, with the ``blocks`` it holds."""
        if "plain" in self.form or self.role != ROLE_LLM:
            return dict(self.attrs.get("extra") or {})
        parts = self.parts
        held = facts_beside(self.attrs, parts)["extra"]
        if "top" not in self.form:
            held["blocks"] = blocks_from(parts)
        return held

    def _extra(self) -> Any:
        from .reading.parts import extra_text

        raw = self.attrs.get("extra")
        if raw is not None and not isinstance(raw, dict):
            return raw
        as_text = self.form.get("extra_as", "dict" if self.role == ROLE_CODE else "text") == "text"
        return extra_text(self.extra()) if as_text else self.extra()


def read_together(sources: Iterable[RecordSource]) -> None:
    """Read what these nodes hold in one read of their record."""
    waiting: dict[int, list[RecordSource]] = {}
    for source in sources:
        waiting.setdefault(id(source.conversation), []).append(source)
    for found in waiting.values():
        for at in range(0, len(found), 50):     # short reads: a fold of the journal waits for them
            piece = found[at:at + 50]

            def read(db: sqlite3.Connection, piece: list[RecordSource] = piece) -> None:
                if len(piece) == 1:
                    piece[0].read(db)
                    return
                conversation = piece[0].conversation
                began = conversation.round_now()
                contents = reading.contents(db, conversation.record.files, [s.n for s in piece],
                                            {s.n for s in piece if s.role != ROLE_CODE})
                for source, (bodies, parts) in zip(piece, contents, strict=True):
                    source._parts, source._bodies = parts, bodies
                    conversation.was_read(source, bodies, parts, began)
            found[0].conversation.ask(read)


def call_of_row(conversation: "Conversation", row: tuple[Any, ...]) -> Call:
    """The node of a row with the columns ``NODE_ROW``."""
    n, id, role, kind, name, _predecessor, _caller, _depth, created, ended, state, _hidden, changed, _brief = row[:14]
    attrs: dict[str, Any] = conversation.record.files.facts(row[14]) or {}
    form = attrs.pop("form", None) or {}
    attrs.pop("corrected", None), attrs.pop(reading.REPLACED, None)
    if role == ROLE_CODE:
        for fact in TURN_FACTS & attrs.keys():
            del attrs[fact]
    metadata = dict(attrs)
    word = attrs.get("status")
    if (word is None and state != "done") or (word is not None and state_of(word) != state):
        metadata["status"] = state      # changed since by who writes the record itself
    if role == ROLE_LLM and "plain" not in form:
        metadata.pop("extra", None)
        metadata["blocks" if "top" in form else "extra"] = UNREAD
        if "top" in form and "extra" in attrs:
            metadata["extra"] = UNREAD
    elif "extra" in attrs and isinstance(attrs["extra"], dict):
        metadata["extra"] = UNREAD
    if "seen" in form:
        metadata[MODEL_CALL] = UNREAD
    to = form.get("to") or {}
    predecessor = to.get("predecessor") or row[15]
    if kind == SUMMARY and "first" in attrs:
        metadata.pop("first", None), metadata.pop("last", None)
        metadata["covers_ids"] = UNREAD
        predecessor = to.get("predecessor") or conversation.before(attrs.get("first"))
    source = RecordSource(conversation, n, id, role, name or "", attrs, form, ended is None, changed)
    return stored_call({
        "id": id, "created_at": created / 1000, "seq": n, "role": form.get("role", role), "name": name or "",
        "caller": to.get("caller") or row[16] or "", "predecessor": predecessor,
        "metadata": UnreadDict(metadata.items(), source, "metadata.") if UNREAD in metadata.values() else metadata,
    }, source)


# Parts and blocks


def said_of(part: StoredPart) -> dict[str, Any]:
    """The call of a part as the model made and read it: ``tool``, ``tool_call_id``, ``input``, ``result``, ``is_error``."""
    node = part.node
    assert node is not None
    form = node.attrs.get("form") or {}
    facts = {"tool": form.get("seen_name", node.name), "tool_call_id": node.attrs.get("tool_call_id"),
             "input": node.seen_input, "result": node.seen_output, "is_error": bool(node.attrs.get("is_error"))}
    return {**facts, **{key: part.attrs[key] for key in _SAID if key in part.attrs}}


def state_of_part(part: StoredPart) -> dict[str, str] | None:
    """The state of the call a part stands for (``call_state.state_of_call``); None for a part that is no call.

    What the reply says of its call counts before what the call's node says.
    """
    if part.type == "x.tool":
        # Only a call its provider ran has no id, and so no node: it is over when it is said.
        return state_of_call("done", part.attrs.get("outcome"), bool(part.attrs.get("is_error")))
    if part.type != "call":
        return None
    node = part.node
    assert node is not None
    said = {**node.attrs, **part.attrs}
    details = (node.bodies.get(RECEIPT) or {}).get("details") or node.attrs.get("details")
    return state_of_call(node.status, said.get("outcome"), bool(said.get("is_error")), details, said.get("waits_for"))


def attrs_beside_call(part: StoredPart) -> dict[str, Any]:
    return {key: value for key, value in part.attrs.items() if key not in _SAID and key != "runtime_notes"}


def facts_beside(attrs: Mapping[str, Any], parts: Iterable[StoredPart]) -> dict[str, Any]:
    """What a reply records beside its parts, as its row has it, given those of its parts that grew."""
    held = attrs.get("extra")
    facts = dict(held) if isinstance(held, dict) else {}
    if "stream_seq" in facts:
        facts["stream_seq"] = max(int(facts["stream_seq"] or 0), *(part.frame for part in parts if part.frame is not None), 0)
    return {"extra": facts}


#: Blocks no part of the record says in its own form, by the type they are kept under.
_KEPT_AS = {"x.steering": "steering", "x.tool": "tool"}


def block_from(part: StoredPart) -> dict[str, Any]:
    """A stored part as the clients' frames carry it."""
    if part.type == "call":
        return {"type": "tool", **said_of(part), **attrs_beside_call(part)}
    attrs = ({key: value for key, value in part.attrs.items() if key != "runtime_notes"}
             if "runtime_notes" in part.attrs else part.attrs)
    text = {} if part.text is None else {"text": part.text}
    if part.type == "steer":
        assert part.node is not None
        return {"type": "steering", "message_id": part.node.id, **text, **attrs}
    kind = _KEPT_AS.get(part.type, part.type)
    return {"type": kind, **text, **attrs}


def text_of(parts: Iterable[StoredPart]) -> str:
    """The flat text of a message's parts, by the one rule of ``reply_text``; what no client shows ends no passage."""
    return replies.reply_text(part for part in parts if part.type not in UNSEEN)


def blocks_from(parts: Iterable[StoredPart]) -> list[dict[str, Any]]:
    """The parts of a reply as the clients' frames carry them. A ``round`` part marks where the next response begins."""
    parts = list(parts)
    starts = any(part.type == "round" for part in parts)
    blocks: list[dict[str, Any]] = []
    for part in parts:
        if part.type == "round":
            starts = True
        elif part.type not in UNSEEN:
            block = block_from(part)
            if starts and part.type != "steer":
                block["round_start"], starts = True, False
            blocks.append(block)
    return blocks


# The fields of a conversation

#: The fields the catalog reads, by the names they have in the product.
FIELDS = {"project_id": "project", "created_at": "created", "updated_at": "updated"}
_NAMES = {stored: name for name, stored in FIELDS.items()}
_TIMES = frozenset({"created_at", "updated_at"})
#: Fields of the product that are not a value of their own in the space ``field``.
_MADE = frozenset({"id", "head_id", "last_node_id", "active_branch_id", "branch_refs", "branches", "merged_heads"})
#: The branch of a conversation that never recorded one.
MAIN = "main"
#: A merged line that never was a branch of its own has a row under this and the number of its head.
MERGED = "merged:"
#: A line that is no recorded branch, and that something is known of, has a row under this and the id of its last message.
NAMED = "named:"


#: What the row of a branch has besides its settings.
_PLACED = frozenset({"head", "selected", "merged_into"})
#: What is known of a line by the message it ends at. ``name_from`` are the messages its name was made from: they are
#: purged with it.
_KNOWN = frozenset({"name", "name_from", "name_locked", "auto_named", "name_gen_count", "turns", "archived", "archived_at",
                    "archived_reason", "created_at", "updated_at", "scheduled_task_id"})
#: Of these, what the record of a branch says too.
_BOTH = frozenset({"scheduled_task_id"})


def _is_live(ref: Any) -> bool:
    return isinstance(ref, Mapping) and ref.get("status") != "aborted"


def fields_of(fields: Mapping[str, Any], branches: Mapping[str, Any], ids: Mapping[int, str], session_id: str) -> dict[str, Any]:
    """The fields of a conversation as the product knows them, from its items."""
    meta = {_NAMES.get(key, key): value for key, value in fields.items() if key not in ("id", "branch", "removed")}
    for name in _TIMES & meta.keys():
        meta[name] = meta[name] / 1000
    if fields.get("created") is not None:
        meta["id"] = session_id
    active = fields.get("branch")
    if active is not None:
        meta["active_branch_id"] = active
    refs, merged = {}, list(fields.get("merged_heads") or ())
    known: dict[str, list[tuple[bool, str, dict[str, Any]]]] = {}
    for key, value in branches.items():
        head = value.get("head_id") or ids.get(value.get("head"))
        if value.get("merged_into") and head:
            merged.append(head)
        about = {name: held for name, held in value.items() if name in _KNOWN}
        if head and about and _is_live(value):
            known.setdefault(head, []).append((key != (active or MAIN), key, about))
        if key.startswith((MERGED, NAMED)):
            continue
        if key == (active or MAIN):
            meta["head_id"] = value.get("selected") or ids.get(value.get("head"))
        if value.keys() - _PLACED - _KNOWN:
            refs[key] = {**{name: held for name, held in value.items() if name not in (*_PLACED, *(_KNOWN - _BOTH))}, "head_id": head}
    if merged:
        meta["merged_heads"] = merged
    for head, rows in known.items():
        rows.sort(key=lambda row: row[0])       # the branch the conversation is on names the message all of them end at
        for beside, key, about in rows:
            if key not in refs or not beside or not any(
                    other != key and _is_live(ref) and ref["head_id"] == head for other, ref in refs.items()):
                meta.setdefault("branches", {}).setdefault(head, about)
            else:
                refs[key]["label"] = about
    if refs:
        meta["branch_refs"] = refs
    return meta


def items_of(meta: Mapping[str, Any], find: Any) -> tuple[dict[str, Any], dict[str, Any]]:
    """The items of the spaces ``field`` and ``branch`` that hold these fields. ``find(id)`` gives a node's number.

    ``merged_into`` is ``True`` for a branch that is merged: the caller knows whether it was before, and into which.
    """
    fields = {FIELDS.get(name, name): round(value * 1000) if name in _TIMES and value is not None else value
              for name, value in meta.items() if name not in _MADE}
    active = meta.get("active_branch_id")
    if active is not None:
        fields["branch"] = active
    branches: dict[str, Any] = {}
    refs = {key: ref for key, ref in (meta.get("branch_refs") or {}).items() if isinstance(ref, Mapping)}
    known = {id: about if isinstance(about, dict) else {"name": about} for id, about in (meta.get("branches") or {}).items()}
    for key, ref in refs.items():
        head = ref.get("head_id")
        number = find(head) if head else None
        branches[key] = {**{name: value for name, value in ref.items() if name not in ("head_id", *_PLACED)}, "branch_id": key,
                         "head": number, **({"head_id": head} if head and number is None else {})}
        if not _is_live(ref):
            continue
        shared = key != active and any(other != key and _is_live(held) and held.get("head_id") == head for other, held in refs.items())
        label = branches[key].pop("label", None)
        about = None if shared else known.pop(head, None)
        if about is None and label:
            about = label if isinstance(label, dict) else {"name": label}
        branches[key].update(about or {})
    head = meta.get("head_id")
    if head or active or "head_id" in meta:
        entry = branches.setdefault(active or MAIN, {})
        number = find(head) if head else None
        if (active or MAIN) not in refs:
            entry.update(known.pop(head, None) or {})
        elif entry.get("head") != number and "head_id" not in entry and entry.get("head") is not None:
            entry["head_id"] = refs[active].get("head_id")      # its record is behind the head
        entry["head"] = number
        if head and number is None:
            entry["selected"] = head        # a message that is written later
    for id, about in known.items():
        number = find(id)
        branches[f"{NAMED}{id}"] = {**about, "head": number, **({"head_id": id} if number is None else {})}
    unwritten = []
    for id in meta.get("merged_heads") or ():
        n = find(id)
        if n is None:
            unwritten.append(id)
            continue
        rows = [row for key, row in branches.items() if row.get("head") == n and "head_id" not in row]
        for row in rows or [branches.setdefault(f"{MERGED}{n}", {"head": n})]:
            row["merged_into"] = True
    if unwritten:
        fields["merged_heads"] = unwritten
    return {key: value for key, value in fields.items() if value is not None}, branches


__all__ = [
    "FIELDS", "JOINED", "MAIN", "NODE_ROW", "OPEN", "READS", "RECEIPT", "SUMMARY", "TURN_FACTS", "UNSEEN",
    "RecordSource", "attrs_beside_call", "block_from", "blocks_from", "call_of_row", "facts_beside", "fields_of",
    "items_of", "read_together", "said_of", "state_of", "state_of_part",
]
