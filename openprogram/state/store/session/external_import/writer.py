"""Write the turns of another agent into a conversation as the nodes a native turn has.

Per turn: a message after the reply before it, one reply with a part for each
passage and call in its order, and one node per call that hangs off the reply.
What is written is what the source added (``shown.NewTurn``): of a reply that
grows the new parts and the results that came, never the reply again. A turn
that says something else now is corrected in place, part by part.

Every node is stamped ``imported_from``: the chat labels the conversation by
it, and the context renderer replays the other agent's calls as text, since
those tools do not exist here. ``source`` says that its content may be
corrected (``record.write.Write.correct``).
"""
from __future__ import annotations

import hashlib
import re
import time
from typing import Any, Optional

from openprogram.state.store.record import reading
from openprogram.state.store.record.nodes import NewPart, Part
from openprogram.state.store.record.schema import INPUT, OPEN, OUTPUT, SEEN_INPUT, SEEN_OUTPUT
from openprogram.state.store.session.nodes import Call, ROLE_LLM, ROLE_USER
from openprogram.state.store.session.record_form import said_of
from openprogram.state.store.session.record_nodes import milliseconds, same, withdraw
from openprogram.state.store.session.session_node_writer import SessionNodeWriter

from .reading import Wanted
from .shown import NewTurn

ROOT = "ROOT"
_UNSAFE_ID = re.compile(r"[^A-Za-z0-9_.-]")


def node_prefix(agent: str, source_id: str) -> str:
    digest = hashlib.sha1(f"{agent}:{source_id}".encode("utf-8")).hexdigest()[:10]
    return f"imp{digest}"


def user_id(prefix: str, number: int) -> str:
    return f"{prefix}_{number:04d}"


def reply_id(prefix: str, number: int) -> str:
    return f"{user_id(prefix, number)}_reply"


class TurnWriter:
    """The turns of one source in one write of its conversation. ``conversation`` is in that write
    (``SessionStore._head_file_lock``), ``w`` is the write."""

    def __init__(self, store: Any, conversation: Any, w: Any, agent: str, source_id: str) -> None:
        self._store, self._conversation, self._w = store, conversation, w
        self._session_id = conversation.session_id
        self._stamp = {"agent": agent, "source_id": source_id}
        self.prefix = node_prefix(agent, source_id)
        #: Whether text was taken out of the conversation: no file of it may hold that afterwards.
        self.took_out = False

    def free(self, number: int) -> int:
        """The first number from ``number`` on that no turn has."""
        while self._w.find(user_id(self.prefix, number)) is not None:
            number += 1
        return number

    def root(self, created: Optional[float]) -> None:
        """What every conversation begins with."""
        if self._w.find(ROOT) is None:
            self._append([Call(id=ROOT, created_at=created or time.time(), role=ROLE_USER, output="",
                               metadata={"display": "root"})])

    def _append(self, nodes: list[Call]) -> None:
        SessionNodeWriter(self._store, self._session_id, advance_head=False).append_many(nodes)

    def add(self, turn: NewTurn, number: int, predecessor: str, *, running: bool) -> str:
        """Write a turn that is not here; the id of its reply."""
        user, reply = user_id(self.prefix, number), reply_id(self.prefix, number)
        started = turn.timestamp or time.time()
        text, media = with_pictures(self._store, self._session_id, turn)
        self._append([
            Call(id=user, created_at=started, role=ROLE_USER, output=text, caller=ROOT, predecessor=predecessor,
                 metadata={"source": "import", "imported_from": self._stamp, **_identity(turn),
                           **({"media": media} if media else {})}),
            Call(id=reply, created_at=started, role=ROLE_LLM, name=turn.model, predecessor=user, metadata={
                "source": "import", "imported_from": self._stamp, "started_at": started, "status": "running"})])
        n = self._w.find(reply)
        self._add_blocks(n, reply, turn, running)
        self._state(n, turn, running)
        return reply

    def go_on(self, number: int, turn: NewTurn, *, was_open: bool, running: bool) -> bool:
        """Write what a reply that is here in part got since (``turn.skip``). Whether that was anything.
        ``was_open``: it was written as still being answered."""
        reply = reply_id(self.prefix, number)
        w, n = self._w, self._w.find(reply)
        if n is None:
            return False
        state, hidden = w.sql("SELECT status, hidden FROM node WHERE n=?", (n,)).fetchone()
        if state == "purged" or hidden is not None:
            return False        # the owner took it out, with whatever follows
        if was_open and state not in OPEN:
            raise Wanted()      # something else ended it (a restart of the program) and may have written into it
        changed = bool(turn.blocks or turn.late) or (state in OPEN) != running
        if not changed:
            return False
        for at, result, is_error in turn.late:
            call = w.sql("SELECT ref FROM part WHERE node=? AND idx=? AND type='call'", (n, at)).fetchone()
            if call is not None:
                self._answer(call[0], result, is_error)
        self._add_blocks(n, reply, turn, running)
        self._state(n, turn, running)
        self._conversation._changed("node.patch", (reply,), ("extra", "output"))
        return True

    def _state(self, n: int, turn: NewTurn, running: bool) -> None:
        """What a reply is besides its parts."""
        w = self._w
        state, name = w.sql("SELECT status, name FROM node WHERE n=?", (n,)).fetchone()
        now = "running" if running else "done" if turn.answered else "stopped"
        attrs: dict[str, Any] = {}
        if turn.model and turn.model != name:
            attrs.update(model=turn.model, token_model=turn.model)
        elif turn.model and not turn.skip:
            attrs.update(model=turn.model, token_model=turn.model)
        if not running:
            ended = turn.ended_at or turn.timestamp
            attrs.update(completed_at=ended or time.time(), import_digest=turn.digest,
                         status="completed" if turn.answered else "cancelled")
            # A call that got no result does not go on without its turn.
            for call, in w.sql("SELECT n FROM node INDEXED BY node_open WHERE ended IS NULL AND caller=?", (n,)).fetchall():
                w.set(call, status="done")
            w.set(n, status=now, ended=milliseconds(ended), name=turn.model or None, attrs=attrs)
        elif state != now or attrs:
            w.set(n, status=now if state != now else None, name=turn.model or None,
                  attrs={**attrs, "status": None, "completed_at": None})

    def _add_blocks(self, n: int, reply: str, turn: NewTurn, running: bool) -> None:
        if not turn.blocks:
            return
        if not turn.skip:       # until it said something, it was a reply that has only its text
            self._no_longer_plain(n)
        for block in turn.blocks:
            if block["type"] == "tool":
                self._w.part(n, "call", ref=self._add_call(n, reply, block, turn, running))
            else:
                self._w.part(n, block["type"], block["text"])

    def _no_longer_plain(self, n: int) -> None:
        form = (reading.json_cell(self._w.sql("SELECT attrs FROM node WHERE n=?", (n,)).fetchone()[0]) or {}).get("form") or {}
        if "plain" in form or "unsaid" in form:
            self._w.set(n, attrs={"form": {key: value for key, value in form.items() if key not in ("plain", "unsaid")} or None})

    def _add_call(self, n: int, reply: str, block: dict[str, Any], turn: NewTurn, running: bool) -> int:
        w = self._w
        named = id = f"{reply}_t_{_UNSAFE_ID.sub('_', block['call_id'])[:80]}"
        again = 1
        while w.find(id) is not None:
            again += 1
            id = f"{named}_{again}"
        waits = running and block["result"] is None
        call = w.node(id, "code", caller=n, name=block["name"], status="running" if waits else "done",
                      created=milliseconds(block["timestamp"] or turn.timestamp or time.time()),
                      attrs={"tool_call_id": block["call_id"], "source": "import", "imported_from": self._stamp,
                             **({"is_error": True} if block["is_error"] else {})})
        w.body(call, INPUT, block["input"])
        if block["result"] is not None:
            w.body(call, OUTPUT, block["result"])
        return call

    def _answer(self, call: int, result: Optional[str], is_error: bool) -> None:
        w = self._w
        if w.sql("SELECT status FROM node WHERE n=?", (call,)).fetchone()[0] == "purged":
            return
        if result is not None and w.sql("SELECT 1 FROM body WHERE id=?", (call * 16 + OUTPUT,)).fetchone() is None:
            w.body(call, OUTPUT, result)
        w.set(call, status="done", attrs={"is_error": True if is_error else None})

    # A turn that is here and says something else now

    def correct(self, user: int, reply: Optional[int], turn: NewTurn, *, running: bool) -> bool:
        """Make the message ``user`` and its ``reply`` say what ``turn``, given whole, says. Whether that
        changed anything. What the owner purged or deleted stays as it is."""
        w = self._w
        id, state, hidden, attrs = w.sql("SELECT id, status, hidden, attrs FROM node WHERE n=?", (user,)).fetchone()
        if state == "purged" or hidden is not None:
            return False
        node = None if reply is None else reading.node_by_n(w._db, reply)
        if node is not None and node.attrs.get("import_digest") == turn.digest and node.open == running:
            return False
        changed = self._correct_message(user, id, reading.json_cell(attrs) or {}, turn)
        if node is None or node.status == "purged" or node.hidden is not None:
            return changed
        assert reply is not None
        parts = reading.parts(w._db, w.database.files, node, with_bodies=True)
        if any(part.open for part in parts):        # a writer that ended left it so
            for part in parts:
                if part.open:
                    w.close_part(reply, part.idx)
        replaced: dict[int, Optional[NewPart]] = {}
        left = {part.node.n for part in parts if part.type == "call" and part.node is not None}
        said = [part for part in parts if part.type not in ("round", "view")]
        if len(said) != len(parts):
            replaced.update((part.idx, None) for part in parts)     # made of a turn that ran here
            said = []
        for part, block in zip(said, turn.blocks):
            if block["type"] != "tool":
                if part.type != block["type"] or (part.text or "") != block["text"]:
                    self._note(part, block["text"] if part.type == block["type"] else "")
                    replaced[part.idx] = NewPart(block["type"], block["text"])
                continue
            if part.type == "call" and part.node is not None and part.node.status == "purged":
                left.discard(part.node.n)
                continue
            if part.type == "call" and part.node is not None and part.node.attrs.get("tool_call_id") == block["call_id"]:
                left.discard(part.node.n)
                if self._correct_call(part, block, running) or part.attrs:
                    replaced[part.idx] = NewPart("call", None, part.node.n)
                continue
            self._note(part, "")
            replaced[part.idx] = NewPart("call", None, self._add_call(reply, node.id, block, turn, running))
        for part in said[len(turn.blocks):]:
            self._note(part, "")
            replaced[part.idx] = None
        bodies = {OUTPUT: None} if w.sql("SELECT 1 FROM body WHERE id=?", (reply * 16 + OUTPUT,)).fetchone() else None
        if replaced or bodies:
            w.correct(reply, parts=replaced, bodies=bodies, revised=True)
            changed = True
        self._take_calls_out(left)
        if len(turn.blocks) > len(said):
            rest = NewTurn(**{**vars(turn), "blocks": turn.blocks[len(said):], "skip": 0})
            self._add_blocks(reply, node.id, rest, running)
            changed = True
        elif turn.blocks:
            self._no_longer_plain(reply)
        changed = changed or node.open != running
        self._state(reply, turn, running)
        if changed:
            self._conversation._changed("node.patch", (node.id,), ("extra", "output", "metadata"))
        return changed

    def _note(self, part: Part, now: str) -> None:
        """Whether the text of a part goes, or only grows."""
        if part.type == "call" or not now.startswith(part.text or ""):
            self.took_out = True

    def _correct_message(self, n: int, id: str, attrs: dict[str, Any], turn: NewTurn) -> bool:
        text, media = with_pictures(self._store, self._session_id, turn)
        was = "".join(part.text or "" for part in reading.parts(
            self._w._db, self._w.database.files, reading.node_by_n(self._w._db, n)) if part.type == "text")
        if attrs.get("media") and (here := self._conversation.get(id)) is not None:
            attrs = {**attrs, "media": here.metadata.get("media")}      # with the paths a reader has
        facts = {key: value for key, value in {**_identity(turn), "media": media or None}.items() if attrs.get(key) != value}
        if was == text and not facts:
            return False
        if was != text:
            self.took_out = self.took_out or not text.startswith(was)
        self._conversation.change(id, {"output": text} if was != text else {}, facts)
        return was != text

    def _correct_call(self, part: Part, block: dict[str, Any], running: bool) -> bool:
        node = part.node
        assert node is not None
        if node.status == "purged":
            return False
        said, w = said_of(part), self._w
        bodies = {}
        for name, own, seen in (("input", INPUT, SEEN_INPUT), ("result", OUTPUT, SEEN_OUTPUT)):
            if not same(said[name], block[name]) or seen in node.bodies:
                self.took_out = self.took_out or said[name] is not None
                bodies[own] = block[name]
                if seen in node.bodies:
                    bodies[seen] = None
        name = block["name"] if said["tool"] != block["name"] or node.name != block["name"] else None
        if bodies or name:
            w.correct(node.n, name=name, bodies=bodies, revised=True)
        waits = running and block["result"] is None
        if node.open != waits or bool(node.attrs.get("is_error")) != block["is_error"]:
            w.set(node.n, status="running" if waits else "done", attrs={"is_error": block["is_error"] or None})
        return bool(bodies or name)

    def _take_calls_out(self, calls: set[int]) -> None:
        """Calls the source no longer has: nothing they were given or gave stays."""
        w = self._w
        for call in calls:
            if w.sql("SELECT status FROM node WHERE n=?", (call,)).fetchone()[0] == "purged":
                continue
            sides = [side for side, in w.sql("SELECT id - ?1 FROM body WHERE id BETWEEN ?1 AND ?1 + 15", (call * 16,))]
            if sides:
                w.correct(call, bodies=dict.fromkeys(sides), revised=True)
            self.took_out = True
            withdraw(w, [call])


def _identity(turn: NewTurn) -> dict[str, Any]:
    """What a message is found again by."""
    return {"import_fingerprint": turn.fingerprint, "import_id": turn.message_id}


def with_pictures(store, session_id: str, turn: NewTurn) -> tuple[str, list[dict]]:
    """The text of ``turn`` with each picture's placeholder made an
    attachment marker of its bytes, kept in the conversation's ``files/`` as a picture
    sent here is, and the message's ``metadata.media`` (so a turn here sends the
    pictures again). A picture with no placeholder of its own follows the one before
    it; one whose bytes the transcript lacks, or that cannot be kept, stays as it was."""
    text = turn.text
    if not any(data for data, _mime, _place in turn.images):
        return text, []
    from pathlib import Path
    from openprogram.state.messages.attachment_markers import format_marker
    from openprogram.state.store.session.files import media as _media
    try:
        session_dir = store._session_dir(session_id)  # noqa: SLF001 - the conversation's own folder
    except Exception:  # noqa: BLE001
        return text, []
    kept: list[dict] = []
    cursor = 0  # where the picture before ended in ``text``
    for data, mime, place in turn.images:
        at = text.find(place, cursor) if place else -1
        record = _media.save(session_dir, data, mime) if data else None
        size = None
        if record is not None:
            try:
                size = Path(record["path"]).stat().st_size
            except OSError:
                record = None
        if record is None:
            cursor = at + len(place) if at >= 0 else cursor
            continue
        kept.append(record)
        name = f"image-{len(kept)}{_media.kept_path(record, session_dir).suffix}"
        marker = format_marker(name, record["path"], size or 0, mime)
        if at >= 0:
            text = text[:at] + marker + text[at + len(place):]
            cursor = at + len(marker)
        else:
            before = "\n\n" if cursor else ""
            after = "\n\n" if not cursor and text else ""
            text = text[:cursor] + before + marker + after + text[cursor:]
            cursor += len(before) + len(marker)
    # The model reads the text first, then the pictures (as a turn sent here does).
    first = 1 if text.strip() else 0
    return text, [{**record, "index": first + n} for n, record in enumerate(kept)]
