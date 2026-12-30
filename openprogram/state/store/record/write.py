"""Writing a record: everything that belongs to one fact, in one transaction."""
from __future__ import annotations

import time
from collections.abc import Iterable, Mapping
from typing import TYPE_CHECKING, Any, Callable, Final

from . import reading
from .database import Purged, Transaction
from .files import IN_FILE, Files, Kept, Named, Packed
from .nodes import NewPart, Operation
from .packing import BRIEF, dumps, loads, pack, plain, unpack, whole_pairs
from .schema import COLUMNS, ENDED, FEATURES, HELD, OPEN, OUTPUT, PRINTED, ROLES, SIDES

if TYPE_CHECKING:
    from .record import Record

#: ``advance(expected=ANY)`` moves the head wherever it is.
ANY: Final = object()
_KEEP: Final = object()

_INSERT = {table: f"INSERT INTO {table}({','.join(columns)}) VALUES({','.join('?' * len(columns))})"
           for table, columns in COLUMNS.items()}


def now() -> int:
    """The time in whole milliseconds."""
    return time.time_ns() // 1_000_000


class Write(Transaction):
    """One write of a record. Nodes are named by their number ``n``, which :meth:`node` returns.

    An error inside the block takes everything back.
    """

    database: "Record"

    def __init__(self, database: "Record", connection: Any, stamp: int) -> None:
        super().__init__(database, connection, stamp)
        self._touched: set[int] = set()     # nodes with new content
        self._stamped: set[int] = set()     # nodes that already carry the stamp of this write

    def _finish(self) -> None:
        """Every node with new content carries the stamp, so that ``changes`` tells of it."""
        for node in self._touched - self._stamped:
            self._change("node", {}, "n=?", (node,))

    def newest(self) -> int:
        """The stamp the record has with what was written so far: that of an earlier write when nothing got a stamp here."""
        return self.stamp if self._touched else self._db.execute(
            "SELECT max(coalesce((SELECT max(changed) FROM node), 0), coalesce((SELECT max(changed) FROM item), 0))").fetchone()[0]

    # -- nodes -----------------------------------------------------------------

    def node(self, id: str, role: str, *, predecessor: int | None = None, caller: int | None = None,
             name: str | None = None, kind: str | None = None, status: str = "done", brief: str | None = None,
             attrs: Mapping[str, Any] | None = None, created: int | None = None, ended: int | None = None) -> int:
        """Add a message (``user``), a reply (``llm``) or a call (``code``); its number.

        ``predecessor`` is the message before it, ``caller`` the node that
        called it. A summary has ``kind="summary"`` and in ``attrs`` the
        numbers ``first`` and ``last`` of the messages it stands for; it has no
        edge, because no message follows it. Add it as ``running`` before the
        messages are read: a purge that comes meanwhile then takes it along.
        """
        if role not in ROLES:
            raise ValueError(f"role {role!r}")
        if kind not in (None, "summary"):
            raise ValueError(f"kind {kind!r}")
        self._check_status(status)
        if kind == "summary" and not reading.covers(
                self._db, (attrs or {}).get("first"), (attrs or {}).get("last")):  # type: ignore[arg-type]
            raise ValueError("the first and last message of a summary are not on one chain")
        if caller is not None:
            self._depth_of(caller, purged_too=False)
        depth = 1 if predecessor is None else self._depth_of(predecessor) + 1
        created = now() if created is None else created
        if ended is None and status not in OPEN:
            ended = created
        cell, names = self._attrs(attrs)
        cursor = self.sql(_INSERT["node"], (
            None, id, role, kind, plain(name), predecessor, caller, depth, created, ended, status, None, self.stamp,
            plain(brief and brief[:BRIEF]), cell))
        assert cursor.lastrowid is not None
        self._take_files(cursor.lastrowid, names)
        self._stamped.add(cursor.lastrowid)
        return cursor.lastrowid

    def _depth_of(self, node: int, purged_too: bool = True) -> int:
        row = self.sql("SELECT depth, status FROM node WHERE n=?", (node,)).fetchone()
        if row is None or (row[1] == "purged" and not purged_too):
            raise self._missing(node)
        return row[0]

    def require_content(self, node: int) -> None:
        """``Purged`` when what this node held was purged: nothing made from it may be written any more."""
        self._depth_of(node, purged_too=False)

    def _missing(self, node: int) -> Exception:
        row = self.sql("SELECT id FROM node WHERE n=?", (node,)).fetchone()
        return LookupError(f"node {node} is not in this record") if row is None else Purged(row[0])

    def find(self, id: str) -> int | None:
        """The number of the node with this public id."""
        row = self.sql("SELECT n FROM node WHERE id=?", (id,)).fetchone()
        return None if row is None else row[0]

    def set(self, node: int, *, status: str | None = None, ended: int | None = None, name: str | None = None,
            brief: str | None = None, attrs: Mapping[str, Any] | None = None, hidden: bool | None = None) -> None:
        """Change the state of a node. In ``attrs`` a key takes its new value whole; ``None`` removes it.

        A status that is over sets ``ended``. ``hidden`` withdraws the node
        with the stamp of this write, or brings it back.
        """
        fields: dict[str, Any] = {}
        if status is not None:
            self._check_status(status)
            fields["status"] = status
            if status not in OPEN:
                fields["ended"] = now() if ended is None else ended
            elif self.sql("SELECT 1 FROM node WHERE n=? AND ended IS NOT NULL", (node,)).fetchone():
                fields["ended"] = None      # only then: a column that is named has its index written again
        elif ended is not None:
            fields["ended"] = ended
        if name is not None:
            fields["name"] = plain(name)
        if brief is not None:
            fields["brief"] = plain(brief[:BRIEF])
        if hidden is not None:
            fields["hidden"] = self.stamp if hidden else None
        if attrs:
            fields["attrs"], dropped = self._merged("node", "n=?", (node,), attrs, node)
        self._change("node", fields, "n=?", (node,))
        self._stamped.add(node)
        if attrs and dropped:
            self._release(node)

    def _change(self, table: str, fields: dict[str, Any], where: str, key: tuple[Any, ...]) -> None:
        if table == "node":
            fields, where = {**fields, "changed": self.stamp}, where + " AND status<>'purged'"
        columns = ",".join(f"{column}=?" for column in fields)
        if not self.sql(f"UPDATE {table} SET {columns} WHERE {where}", (*fields.values(), *key)).rowcount:
            raise self._missing(key[0]) if table == "node" else LookupError(f"{table} {key} is not in this record")

    def _attrs(self, attrs: Mapping[str, Any] | None) -> tuple[str | bytes | None, tuple[Named, ...]]:
        """The cell of these attributes, and the files of this conversation they name."""
        if not attrs:
            return None, ()
        text, names = self.database.files.portable(dumps(attrs), attached=True)
        return pack(text), names

    def _merged(self, table: str, where: str, key: tuple[Any, ...], attrs: Mapping[str, Any],
                node: int) -> tuple[str | bytes | None, bool]:
        """The cell with these attributes put in, and whether it names a file no longer that it named before."""
        row = self.sql(f"SELECT attrs FROM {table} WHERE {where}", key).fetchone()
        text = unpack(row[0]) if row is not None and row[0] is not None else ""
        old = loads(text) if text else {}
        merged = {name: value for name, value in {**old, **attrs}.items() if value is not None}
        cell, names = self._attrs(merged)
        self._take_files(node, names)
        return cell, not self.database.files.named_in(text) <= {name.stored for name in names}

    @staticmethod
    def _check_status(status: str) -> None:
        if status not in OPEN and status not in ENDED:
            raise ValueError(f"status {status!r}")

    # -- content ---------------------------------------------------------------

    def body(self, node: int, side: int, value: Any) -> None:
        """What went into a node or came out of it, once: ``INPUT``, ``OUTPUT``, or a seen side where it differs.

        A large value is better given as ``record.packed(value)``, made before the write.
        """
        if not 0 <= side < SIDES:
            raise ValueError(f"side {side}")
        packed = self._packed(node, value)
        self._touched.add(node)
        self.sql(_INSERT["body"], (node * SIDES + side, packed.form, packed.size, packed.data))
        if side == OUTPUT:
            self.sql("DELETE FROM stream WHERE node=? AND idx=?", (node, PRINTED))

    def part(self, node: int, type: str, text: str | Packed | None = None, *, ref: int | None = None,
             attrs: Mapping[str, Any] | None = None) -> int:
        """Add a finished part at the end of a node; its ``idx``.

        ==========  ============================================================
        text,       ``text``; in ``attrs`` what the provider needs back
        thinking
        call        ``ref``: the call. Its input and result are only there
        steer       ``ref``: the user's message that arrived during the turn
        file        made by :meth:`file`
        round       the end of one response of the model: model, usage, stop
                    reason, action id, digests of prompt and tools. With
                    ``failed`` it was asked again: what came since the round
                    before is then not part of a request, but for a ``steer``
        note        an unshown runtime note given to the model between two
                    responses, replayed so later turns keep the cached prefix
        view        made by :meth:`view`
        x.<name>    a type of an extension; ``text`` says it in words
        ==========  ============================================================
        """
        if (type in ("call", "steer")) != (ref is not None):
            raise ValueError(f"a part of type {type!r} {'needs' if ref is None else 'takes no'} ref")
        form, cell = None, None
        if text is not None:
            packed = self._packed(node, text)
            if not packed.form.startswith("text"):
                raise TypeError("the text of a part is a string")
            form, cell = packed.form, packed.data
        return self._add_part(node, type, form, ref, cell, attrs)

    def _add_part(self, node: int, type: str, form: str | None, ref: int | None, cell: Any,
                  attrs: Mapping[str, Any] | None) -> int:
        about, names = self._attrs(attrs)
        self._take_files(node, names)
        idx = self.sql(
            "INSERT INTO part(node, idx, type, form, ref, text, attrs) "
            "SELECT ?1, coalesce(max(idx) + 1, 0), ?2, ?3, ?4, ?5, ?6 FROM part WHERE node=?1 RETURNING idx",
            (node, type, form, ref, cell, about)).fetchall()[0][0]
        self._touched.add(node)
        return idx

    def open_part(self, node: int, type: str, *, attrs: Mapping[str, Any] | None = None) -> int:
        """Begin a part whose text arrives in pieces; its ``idx``."""
        return self._add_part(node, type, "open", None, None, attrs)

    def add_text(self, node: int, idx: int, text: str, frame: int) -> None:
        """One more piece of an open part. ``frame`` counts the pieces; a client resumes from it.

        For a running call, ``idx=PRINTED`` holds what it prints until its
        output is written. Written with ``write(durable=False)``, and not a
        change: nobody is told by ``changes()``. ``ValueError`` when the part
        or the call is over.
        """
        # A purge ends a call and takes the open parts away, so this asks for both.
        if idx == PRINTED:
            open = self.sql("SELECT ended FROM node WHERE n=?", (node,)).fetchone() == (None,)
        else:
            open = self.sql("SELECT form FROM part WHERE node=? AND idx=?", (node, idx)).fetchone() == ("open",)
        if not open:
            self._depth_of(node, purged_too=False)
            raise ValueError(f"nothing of node {node} is still written at {idx}")
        self.sql(_INSERT["stream"], (node, idx, frame, pack(text)))

    def close_part(self, node: int, idx: int, text: str | Packed | None = None, *,
                   attrs: Mapping[str, Any] | None = None) -> None:
        """End an open part with the pieces it got, or with ``text`` in their place.

        The part of a writer that died is closed with ``attrs={"cut": True}``.
        """
        if text is None:
            text = whole_pairs("".join(unpack(cell) for cell, in self.sql(
                "SELECT text FROM stream WHERE node=? AND idx=? ORDER BY frame", (node, idx))))
        self._depth_of(node, purged_too=False)
        packed = self._packed(node, text)
        fields: dict[str, Any] = {"form": packed.form, "text": packed.data}
        if attrs:
            fields["attrs"], dropped = self._merged("part", "node=? AND idx=?", (node, idx), attrs, node)
        self._change("part", fields, "node=? AND idx=?", (node, idx))
        if attrs and dropped:
            self._release(node)
        self.sql("DELETE FROM stream WHERE node=? AND idx=?", (node, idx))
        self._touched.add(node)

    def file(self, node: int, content: Kept | bytes | str, *, name: str | None = None, type: str | None = None,
             attrs: Mapping[str, Any] | None = None) -> str:
        """Attach a file, as a part of type ``file``; the name it has in ``files/``.

        ``content`` is what ``record.keep()`` returned, made before the write;
        bytes or a path are kept here, while every other writer waits.
        """
        kept = content if isinstance(content, Kept) else self.database.keep(content, name=name, type=type)
        self._name_file(node, kept, name or kept.name, type or kept.type)
        self._add_part(node, "file", None, None, None, {**(attrs or {}), "file": kept.stored})
        return kept.stored

    def _name_file(self, node: int, kept: Kept, name: str | None, type: str | None) -> None:
        self.database.files.publish(kept)
        self.sql("INSERT OR IGNORE INTO file(stored, node, name, type, size) VALUES(?,?,?,?,?)",
                 (kept.stored, node, name, type, kept.size))

    def _packed(self, node: int, value: Any) -> Packed:
        packed = value if isinstance(value, Packed) else self.database.files.packed(value)
        if packed.kept is not None:
            self._name_file(node, packed.kept, packed.kept.name, packed.kept.type)
        self._take_files(node, packed.names, text=True)
        return packed

    def hold(self, kept: Kept) -> str:
        """Give a file its name before the node that will name it is written; the name.

        The next node whose text or attributes name it takes it over; two that
        hold the same content are for two nodes. One that nobody took goes with
        a sweep a week later.
        """
        self.database.files.publish(kept)
        self._hold(kept.stored, kept.name, kept.type, kept.size)
        return kept.stored

    def hold_from(self, other: Files, stored: str) -> None:
        """:meth:`hold` a file of another conversation, for a node copied from it."""
        self.database.files.share(stored, other)
        path = self.database.files.path(stored)
        if path.exists():
            self._hold(stored, None, None, path.stat().st_size)

    def _hold(self, stored: str, name: str | None, type: str | None, size: int) -> None:
        waiting = (self.get(HELD, stored) or {}).get("for", 0)
        self.put(HELD, stored, {"name": name, "type": type, "size": size, "for": waiting + 1})

    def _take_files(self, node: int, names: Iterable[Named], *, text: bool = False) -> None:
        """This node names these files: one that is held for it, and what it has as an attachment.

        A path that only stands in a text, or in what a command put out, keeps
        no file: a purge of the message it belongs to would leave it on the disk.
        """
        for stored, attached, home in names:
            held = self.get(HELD, stored)
            if home is not None:
                self.database.files.share(stored, Files(home))
            if held is None:
                if not attached or not self.database.files.path(stored).exists():
                    continue
                if text and home is None and self.sql("SELECT role FROM node WHERE n=?", (node,)).fetchone() == ("code",):
                    continue
                row = self.sql("SELECT name, type, size FROM file WHERE stored=? LIMIT 1", (stored,)).fetchone() or (
                    None, None, self.database.files.path(stored).stat().st_size)
            else:
                if held["for"] > 1:
                    self.put(HELD, stored, {**held, "for": held["for"] - 1})
                else:
                    self.sql("DELETE FROM item WHERE space=? AND key=?", (HELD, stored))
                row = (held["name"], held["type"], held["size"])
            self.sql("INSERT OR IGNORE INTO file(stored, node, name, type, size) VALUES(?,?,?,?,?)", (stored, node, *row))

    def view(self, node: int, states: Mapping[int, tuple[str, str | None]]) -> int:
        """From here on the model reads these earlier results shortened: call → its state and the text in its place.

        A call that was purged meanwhile is left out: the text in its place is a piece of it.
        """
        purged = {call for call in states if self.sql(
            "SELECT 1 FROM node WHERE n=? AND status='purged'", (call,)).fetchone()}
        return self.part(node, "view", dumps(
            [[call, state, stub] for call, (state, stub) in states.items() if call not in purged]))

    def correct(self, node: int, *, name: str | None = None, bodies: Mapping[int, Any] | None = None,
                parts: Mapping[int, NewPart | None] | None = None, revised: bool = False) -> None:
        """Replace content of a node that is not over, or of an imported one with what its source says now.

        ``None`` removes it. The writer of a node may take back what it wrote
        until the node is over. Other agents complete and clean a turn in place,
        so a node with ``source`` in its ``attrs`` may change also after that.
        Everything else is written once; only the session store, for callers
        that still replace the text of a finished message, says ``revised``.
        What it replaced is only gone from the disk after the next ``clean()``.
        """
        row = self.sql("SELECT attrs, ended FROM node WHERE n=?", (node,)).fetchone()
        if row is None:
            raise LookupError(f"node {node} is not in this record")
        if not revised and row[1] is not None and (row[0] is None or not loads(unpack(row[0])).get("source")):
            raise PermissionError(f"node {node} is over and was not imported: its content is written once")
        before = self._files_of(node)
        for side, value in (bodies or {}).items():
            self.sql("DELETE FROM body WHERE id=?", (node * SIDES + side,))
            if value is not None:
                self.body(node, side, value)
        for idx, part in (parts or {}).items():
            self.sql("DELETE FROM part WHERE node=? AND idx=?", (node, idx))
            self.sql("DELETE FROM stream WHERE node=? AND idx=?", (node, idx))
            if part is not None:
                packed = None if part.text is None else self._packed(node, part.text)
                if part.type == "file" and (part.attrs or {}).get("file") not in before:
                    raise ValueError("a new file is attached with file()")
                about, names = self._attrs(part.attrs)
                self._take_files(node, names)
                self.sql(_INSERT["part"], (
                    node, idx, part.type, packed and packed.form, part.ref, packed and packed.data, about))
        if bodies or parts:
            self.forget_text(self._let_go(node, before))
        # The search index takes a node anew that was corrected after it read it; parts are otherwise only added.
        self.set(node, name=name, attrs={"corrected": self.stamp} if bodies or parts else None)
        if parts:
            self.note_replaced(node, min(parts))

    def note_replaced(self, node: int, idx: int) -> None:
        """Say that part ``idx`` of a node, and perhaps later ones, are others now. Who shows the node asks from there
        again (:func:`reading.replaced_since`); of the parts behind the last it has it asks anyway."""
        attrs = reading.json_cell(self.sql("SELECT attrs FROM node WHERE n=?", (node,)).fetchone()[0]) or {}
        noted = [list(each) for each in attrs.get(reading.REPLACED) or ()]
        if noted and noted[-1][0] == self.stamp:
            noted[-1][1] = min(noted[-1][1], idx)
        else:
            noted.append([self.stamp, idx])
        self.set(node, attrs={reading.REPLACED: noted[-reading.REPLACED_KEPT:]})

    def _files_of(self, node: int) -> set[str]:
        return {stored for stored, in self.sql("SELECT stored FROM file WHERE node=?", (node,))}

    def _release(self, node: int) -> None:
        if fallen := self._let_go(node, self._files_of(node)):
            self.forget_text(fallen)

    def _let_go(self, node: int, files: set[str]) -> set[str]:
        """Take away the rows of those ``files`` the node does not name any more; which these are."""
        fallen = files - self._stored_in(node) if files else set()     # the same text may stand there again, or in another place
        if fallen:
            fallen -= self._named_in(node)
        for stored in fallen:
            self.sql("DELETE FROM file WHERE stored=? AND node=?", (stored, node))
        return fallen

    def _named_in(self, node: int) -> set[str]:
        """The files the texts and the attributes of a node name."""
        files, names = self.database.files, set[str]()
        for form, data in self.sql(
                "SELECT form, data FROM body WHERE id BETWEEN ?1 AND ?1 + ?2 UNION ALL SELECT form, text FROM part WHERE node=?3 "
                "UNION ALL SELECT 'json', attrs FROM part WHERE node=?3 UNION ALL SELECT 'json', attrs FROM node WHERE n=?3",
                (node * SIDES, SIDES - 1, node)).fetchall():
            if data is None or form in (None, "open"):
                continue
            if form.endswith(IN_FILE):
                try:
                    data = files.read(data)
                except FileNotFoundError:
                    continue    # its text is lost, and names nothing
            names |= files.named_in(unpack(data))
        return names

    def _stored_in(self, node: int) -> set[str]:
        """The names in ``files/`` that the bodies and parts of a node hold."""
        names = {data for form, data in self.sql(
            "SELECT form, data FROM body WHERE id BETWEEN ?1 AND ?1 + ?2 UNION ALL "
            "SELECT form, text FROM part WHERE node=?3", (node * SIDES, SIDES - 1, node))
            if form is not None and form.endswith(IN_FILE)}
        return (names | {(reading.json_cell(attrs) or {}).get("file") for attrs, in self.sql(
            "SELECT attrs FROM part WHERE node=? AND type='file'", (node,))}) - {None}

    def forget_text(self, stored: Iterable[str] = ()) -> None:
        """Mark that text was removed, and perhaps files with it: ``clean()`` sees to it that no file holds it."""
        waiting = {*(self.get("clean", "files") or []), *stored}
        self.put("clean", "text", True)
        self.put("clean", "next", None)     # from the first page again
        self.put("clean", "files", sorted(waiting) or None)

    # -- items -----------------------------------------------------------------

    def get(self, space: str, key: str) -> Any:
        """A named value as this write sees it, or ``None``."""
        row = self.sql("SELECT value FROM item WHERE space=? AND key=?", (space, key)).fetchone()
        return loads(unpack(row[0])) if row is not None and row[0] is not None else None

    def put(self, space: str, key: str, value: Any, *, node: int | None = None) -> None:
        """Set a named value; ``None`` removes it, and readers of changes are told.

        ``node`` is the node a value was made from, for example the first
        message of a title: a purge of that node removes the value. A space,
        a part type or an attribute of an extension is named ``x.<extension>``.
        ``Purged`` when that node was purged before.
        """
        if space == "branch" and node is not None:
            raise ValueError("a branch is not removed with a node: put name_from in its value")
        if node is not None and value is not None:
            self._depth_of(node, purged_too=False)
        self.sql(
            "INSERT INTO item(space, key, value, changed, node) VALUES(?,?,?,?,?) ON CONFLICT(space, key) "
            "DO UPDATE SET value=excluded.value, changed=excluded.changed, node=excluded.node",
            (space, key, None if value is None else pack(dumps(value)), self.stamp, node))

    def change(self, space: str, key: str, fn: Callable[[Any], Any], *, node: int | None = None) -> Any:
        """Set a named value to ``fn(what it is now)``; no other writer comes between. The new value."""
        value = fn(self.get(space, key))
        self.put(space, key, value, node=node)
        return value

    # -- branches --------------------------------------------------------------

    def head(self, branch: str) -> int | None:
        """The last message of a branch."""
        return (self.get("branch", branch) or {}).get("head")

    def advance(self, branch: str, node: int | None, *, expected: Any = ANY) -> bool:
        """Move the head of a branch, which is made when it is not there.

        A writer that began under another head gives that one as ``expected``
        (``None``: no head yet): when somebody moved it meanwhile, nothing
        changes and the answer is ``False``.
        """
        facts = self.get("branch", branch) or {}
        if expected is not ANY and facts.get("head") != expected:
            return False
        if node is not None:
            row = self.sql("SELECT role, kind, caller FROM node WHERE n=?", (node,)).fetchone()
            if row is None:
                raise LookupError(f"node {node} is not in this record")
            if row[1] == "summary" or (row[0] == "code" and row[2] is not None):
                raise ValueError(f"node {node} is beside the chain: no branch ends there")
        self.put("branch", branch, {**facts, "head": node})
        return True

    # -- operations and features -----------------------------------------------

    def operation(self, key: str, kind: str, *, nodes: Iterable[int] = (), state: str = "done",
                  **facts: Any) -> Operation:
        """Begin what the owner asked for under its idempotency key, or find it begun before (``new`` is false).

        ``state="prepared"`` says that work outside this transaction follows,
        such as restoring files; :meth:`settle` ends it. ``facts`` hold what is
        needed to undo it.
        """
        found = self.get("op", key)
        if found is not None:
            return operation_of(key, found)
        value = {"kind": kind, "state": state, "nodes": list(nodes), "facts": facts, "stamp": self.stamp}
        self.put("op", key, value)
        return operation_of(key, value, new=True)

    def settle(self, key: str, state: str, **facts: Any) -> Operation:
        """Give an operation its new state, and add to its facts."""
        found = self.get("op", key)
        if found is None:
            raise LookupError(f"no operation {key!r}")
        value = {**found, "state": state, "facts": {**found.get("facts", {}), **facts}}
        self.put("op", key, value)
        return operation_of(key, value)

    def require(self, feature: str, needs: str, since: str) -> None:
        """This record now uses something older programs get wrong.

        With ``needs="write"`` they may still read it, with ``"read"`` they
        refuse it; both name the version ``since`` that understands it.
        """
        if needs not in ("read", "write"):
            raise ValueError(f"needs {needs!r}")
        if feature not in FEATURES:
            raise ValueError(f"{feature!r} is not in FEATURES: this program would lock itself out")
        self.put("format", feature, {"needs": needs, "since": since})

    def keep_printed(self) -> None:
        """What a running call has printed becomes its output: nobody goes on writing it in this record."""
        for node, in self.sql("SELECT DISTINCT node FROM stream WHERE idx=? AND NOT EXISTS("
                              "SELECT 1 FROM body WHERE id=node * ? + ?)", (PRINTED, SIDES, OUTPUT)).fetchall():
            self.body(node, OUTPUT, whole_pairs("".join(unpack(cell) for cell, in self.sql(
                "SELECT text FROM stream WHERE node=? AND idx=? ORDER BY frame", (node, PRINTED)))))

    # -- rows as they are ------------------------------------------------------

    def rows(self, table: str, rows: Iterable[tuple[Any, ...]]) -> None:
        """Add whole rows with the columns of ``schema.py``: a fork, an import and a repair keep every number."""
        self._db.executemany(_INSERT[table], rows)


def operation_of(key: str, value: dict[str, Any], new: bool = False) -> Operation:
    return Operation(key, value["kind"], value["state"], value.get("nodes") or [], value.get("facts") or {},
                     value.get("stamp") or 0, new)


__all__ = ["ANY", "Write", "now"]
