"""SessionStore messages operations."""
from __future__ import annotations

from collections.abc import Iterator

from openprogram.state.store.catalog.catalog import stamp_of
from openprogram.state.store.record.database import Deleted
from openprogram.state.store.record.nodes import Changes, Message, Row
from openprogram.state.store.record.record import open_record
from openprogram.state.store.record.run_rows import RunWrite, rows_after

from . import shared
from .._message_adapter import TranscriptOutline, outline
from ..change_notices import check_may_write
from ..conversation import Conversation
from ..nodes import with_texts
from ..reading import growth as growing
from ..reading.one_look import one_reading
from ..reading.summaries import is_summary
from ..record_form import JOINED, NODE_ROW
from ..stored_graph import StoredGraph


def _is_conversation_node(node, hidden=()) -> bool:
    """Whether a node is part of the conversation a chat or transcript reads."""
    metadata = node.metadata or {}
    # ``context/*`` nodes record what the context pipeline sent
    # (dag/overview.md §7). They are machinery, not conversation, and
    # stay out of every chat/transcript view. ``get_nodes`` is the
    # raw view for the code that does want them.
    # ``context/summary`` is the exception: §8 makes it an ordinary
    # chain member carrying real conversation content (the recap
    # that stands in for the range it covers), so it is painted
    # and read like any other turn.
    return (
        node.id not in hidden
        and metadata.get("display") != "root"
        and not metadata.get("structural")
        and not shared._is_hidden_context_node(node)
    )


class MessagesOperations:
    def spill_large_node(self, session_id: str, node) -> None:
        """Keep an over-cap node's full text as a file of the conversation and stamp
        ``metadata.spilled`` on it, before the node is written to history.

        Recording is the one moment a node's text is genuinely new, so it
        is the one place spilling belongs — rendering stays a pure read.
        """
        try:
            from ..files import spill as _spill
            from ..files.spill import spill_if_large
            text = node.output
            # Cheap guard first: the overwhelming majority of nodes are
            # small, and this runs on every single append. Without it
            # every append would pay a filesystem round-trip.
            if (not isinstance(text, str)
                    or len(text) <= _spill.NODE_RENDER_CAP
                    or not _spill.SPILL_ENABLED
                    or _spill.bounded_when_made(node)
                    or _spill.never_cut(node)):
                return
            session_dir = str(self._session_dir(session_id))
            known = (node.metadata or {}).get("spilled")
            if (isinstance(known, dict) and known.get("total_chars") == len(text)
                    and str(known.get("path")).startswith(session_dir)):
                return
            stamp = spill_if_large(
                text,
                node_key=node.id,
                session_dir=session_dir,
            )
            if stamp:
                meta = dict(node.metadata or {})
                meta["spilled"] = stamp
                node.metadata = meta
        except Exception as e:  # noqa: BLE001
            # Spilling is an optimisation; never block the write.
            shared._log.debug("spill skipped for %s: %s", session_id, e)


    def write_turn(self, session_id: str, reply_id: str, write: "shared.Callable[[shared.Any], shared.Any]", *,
                   durable: bool = True) -> shared.Any:
        """One step of a running turn, ``write(w)`` with what ``session/record_turns.py`` offers.

        What ``write`` changes through this store belongs to the same transaction.
        """
        with self._opened_for_write(session_id, durable=durable) as pair:
            if pair is None:
                raise KeyError(f"session {session_id} is not there")
            return pair[0].write_turn(reply_id, write, durable=durable)

    @shared.contextmanager
    def writing_run_rows(self, session_id: str, after: list, *, durable: bool = True, wait: float) -> Iterator[RunWrite]:
        """One write of the conversation in which the rows of its runs change.

        Whatever else this thread writes of it meanwhile is part of the same
        transaction. It is entered with the run tables locked, so it takes no
        conversation lock: a caller that also changes messages holds that one
        before. What follows the commit is added to ``after``.
        """
        check_may_write(session_id)      # before there is a file
        self._attach()
        record = open_record(session_id, create=True, root=self.conversations_path)
        conversation = Conversation(record, session_id, written=self._note_written)
        with conversation.writing(durable=durable, wait=wait, after=after) as w:
            rows = RunWrite(w)
            yield rows
        if rows.for_catalog and durable:       # what the catalog says is on the disk before
            after.append(lambda: self._note_written(conversation))

    def state_file(self, session_id: str, name: str) -> "shared.SessionStateFile":
        """A small named document of the session, kept in its record."""
        return shared.SessionStateFile(self, self._session_dir(session_id), name)

    def state_file_at(self, directory: shared.Path, name: str) -> "shared.SessionStateFile":
        return shared.SessionStateFile(self, directory, name)

    def write_state_line(self, directory: shared.Path, name: str, content: str | None) -> None:
        self.change_state_line(directory, name, lambda _now: content)

    def change_state_line(self, directory: shared.Path, name: str, fn) -> str | None:
        """Set a document of the session in this folder to ``fn(its content now)``, in one transaction."""
        pair = self._open(self._id_in(directory), create_if_missing=True)
        return None if pair is None else pair[0].change_document(name, fn)

    def read_run_rows(self, session_id: str, tables, after: int = 0) -> tuple[int, list[tuple]] | None:
        """The rows of a conversation's runs that changed after a stamp, as ``(table, key, value)``, and the
        stamp to ask from the next time. None when there is no such conversation. It waits for no writer."""
        try:
            record = open_record(session_id, root=self.conversations_path)
            return record.visit(lambda db: (stamp_of(db), rows_after(db, tables, after)))
        except (FileNotFoundError, Deleted):
            return None

    def read_turn(self, session_id: str, read: "shared.Callable[[shared.Any, shared.Any], shared.Any]") -> shared.Any:
        """``read(db, files)`` of the record a turn is written in, in one read; None without the session."""
        pair = self._open(session_id)
        return None if pair is None else pair[1].ask(lambda db: read(db, pair[1].record.files))

    def append_message(
        self, session_id: str, msg: dict[str, shared.Any], *, advance_head: bool = True,
    ) -> None:
        """Record one message. ``advance_head=False`` is for rows that hang
        off the conversation, such as attach cards and notices."""
        self._append(session_id, msg, after_head=False, advance_head=advance_head)

    def append_after_head(self, session_id: str, msg: dict[str, shared.Any]) -> None:
        """Append ``msg`` chained onto the head as it stands under the write
        lock, so a writer that reads the head first cannot fork the chain.
        With no head yet it starts the main line at ROOT."""
        self._append(session_id, msg, after_head=True, advance_head=True)

    def _append(
        self, session_id: str, msg: dict[str, shared.Any], *, after_head: bool, advance_head: bool,
    ) -> None:
        pair = self._open(session_id, create_if_missing=True)
        if pair is None:
            return
        session_log, idx = pair
        node = shared._msg_to_node(msg)
        with self._head_file_lock(session_log):
            # Idempotent — skip if id already known.
            if node.id in idx.nodes_by_id:
                return
            head = idx.head_id
            if after_head:
                # No head yet (only a background run's branch, which never
                # moves it): the message starts the main line at ROOT, as a
                # first chat turn does.
                node.predecessor = head or "ROOT"
            predecessor = shared._node_conv_predecessor(node)
            caller = shared._node_caller(node)
            shared._check_append_invariant(session_id, idx, node, predecessor, caller)
            self.spill_large_node(session_id, node)
            session_log.add(node)
            # Advance head only when the conversation actually grew: a
            # caller-less node chained onto the current tip (or the session's
            # first node). Any other insert — a compaction summary, a
            # side-branch write — leaves head alone; explicit moves go
            # through set_head (context/compaction.md §5).
            is_summary_node = (node.metadata or {}).get("covers_ids") is not None
            advanced = (advance_head and not caller and not is_summary_node
                        and (head is None or predecessor == head))
            from ..branch_config import advance_branch, carry_branch
            meta = session_log.read_meta()
            if advanced:
                advance_branch(meta, session_id, node.id, idx.nodes_by_id)
            elif not caller and not is_summary_node:
                carry_branch(meta, predecessor, node.id)
            meta["updated_at"] = shared.time.time()
            self._store_meta(session_log, idx, meta, lists=True)


    def append_messages(self, session_id: str, msgs: list[dict[str, shared.Any]]) -> None:
        for m in msgs:
            self.append_message(session_id, m)


    def update_stream_progress(
        self, session_id: str, node_id: str, *, change: shared.Optional[dict] = None,
        quiet: bool = True, **fields: shared.Any,
    ) -> None:
        """Record a streaming reply's progress.

        ``change`` is what was added since the last write
        (``Conversation.grow``) and is all that is written; ``fields`` are the
        reply as it now stands, written whole without it, and with it only
        the ``metadata`` they bring. ``quiet`` does not wait for the disk and
        tells no observer: a reply's streaming text.
        """
        if change is None:
            self._update_node(session_id, node_id, fields, quiet=quiet)
            return
        with self._opened_for_write_quietly(session_id, quiet) as conversation:
            if conversation is not None:
                metadata = {**(fields.pop("metadata", None) or {}), **(change.get("metadata") or {})}
                conversation.grow(node_id, change, fields, metadata, quiet=quiet)

    def update_node(
        self, session_id: str, node_id: str, **fields: shared.Any,
    ) -> None:
        """Update one current node and record the changed fields."""
        self._update_node(session_id, node_id, fields)

    def merge_node(
        self,
        session_id: str,
        node_id: str,
        change: shared.Callable[[shared.Any], shared.Optional[dict[str, shared.Any]]],
    ) -> bool:
        """Update one node from the node as it is inside the conversation's
        write lock, never from a copy read earlier.

        Two writers that each own part of a node (a synchronous sub-agent's
        caller and the job runner both settle its attach card) keep each
        other's fields this way. ``change(node)`` returns the fields to
        write, as :meth:`update_node` takes them, or None to leave the node
        alone. Returns whether the node was written.
        """
        with self._opened_for_write(session_id) as pair:
            node = pair[1].nodes_by_id.get(node_id) if pair is not None else None
            if node is None:
                return False
            fields = change(node)
            if fields is None:
                return False
            self._update_node(session_id, node_id, dict(fields))
            return True

    def _update_node(self, session_id: str, node_id: str, fields: dict[str, shared.Any], *, quiet: bool = False) -> None:
        with self._opened_for_write(session_id, durable=not quiet) as pair:
            node = pair[1].nodes_by_id.get(node_id) if pair is not None else None
            if node is None:
                return
            metadata = fields.pop("metadata", None)
            # A field a node has no column for lives in its metadata, as it
            # does when the message is first appended.
            metadata = {**(metadata if isinstance(metadata, dict) else {}),
                        **{key: fields.pop(key) for key in list(fields) if not hasattr(node, key)}}
            held = node.metadata or {}
            changed = {key: value for key, value in fields.items() if getattr(node, key) != value}
            changed_meta = {key: value for key, value in metadata.items() if held.get(key) != value}
            if not changed and not changed_meta:
                return
            if "output" in changed:
                spilled = held.get("spilled")
                node.output = changed["output"]
                self.spill_large_node(session_id, node)
                if (node.metadata or {}).get("spilled") != spilled:
                    changed_meta["spilled"] = node.metadata["spilled"]
            pair[0].change(node_id, changed, changed_meta)


    @shared.contextmanager
    def _opened_for_write_quietly(self, session_id: str, quiet: bool):
        """The conversation under its lock, for one write that opens its own transaction."""
        pair = self._open(session_id)
        if pair is None:
            yield None
            return
        self._attach()
        with self._conversation_write_lock(session_id):
            yield pair[0]
        if not quiet:
            self._mark_search_dirty(session_id)


    def merge_node_metadata_batch(
        self,
        session_id: str,
        patches: dict[str, dict[str, shared.Any]],
    ) -> None:
        """Merge metadata into several nodes of one session in one transaction."""
        if not patches:
            return
        with self._opened_for_write(session_id) as pair:
            for node_id, patch in patches.items() if pair is not None else ():
                pair[0].change(node_id, {}, patch)


    def merge_node_metadata(
        self, session_id: str, node_id: str, patch: dict[str, shared.Any],
    ) -> None:
        """Merge metadata into one persisted node without touching session meta."""
        self.merge_node_metadata_batch(session_id, {node_id: patch})


    def stamp_of(self, session_id: str) -> int:
        """The stamp of the last write to the conversation by any process; 0 for none. Text that is
        still arriving is not a change (``Write.add_text``)."""
        pair = self._open(session_id)
        return 0 if pair is None else pair[1].stamp()

    def screen(
        self, session_id: str, head_id: shared.Optional[str] = None, *, items: int = 60,
        before: shared.Optional[tuple[str, int]] = None,
    ) -> list[Message]:
        """The last messages of the branch that ends at ``head_id`` (default: the head) with about ``items``
        parts in all: what a client shows first. ``before`` takes the ``place`` of the first message of the
        screen that follows. Reads what it returns and nothing else; calls come without input and result."""
        pair = self._open(session_id)
        if pair is None or not (head := head_id or pair[1].head_id):
            return []
        return pair[1].record.screen(head, items, before)

    def structure(self, session_id: str) -> list[Row]:
        """Every node with its edges and its state and without content: for a map of the whole conversation."""
        pair = self._open(session_id)
        return [] if pair is None else pair[1].record.structure()

    def changes(self, session_id: str, stamp: int) -> Changes:
        """The nodes and items any process changed after ``stamp``, as they are now, and the stamp to ask from next."""
        pair = self._open(session_id)
        return Changes([], [], stamp) if pair is None else pair[1].record.changes(stamp)

    def transcript_outline(self, session_id: str) -> list[dict[str, shared.Any]]:
        """``get_messages`` for a reader of the conversation's shape: the same
        rows, whose texts are read only when asked for."""
        pair = self._open(session_id)
        if pair is None:
            return []
        idx = pair[1]
        hidden = idx.hidden
        return [shared._node_to_outline(n, session_id) for n in idx.all_nodes() if _is_conversation_node(n, hidden)]

    def transcript_beside_calls(self, session_id: str) -> tuple[list[shared.Call], list[dict[str, shared.Any]]]:
        """The nodes of the conversation but the calls nothing hangs from, and ``transcript_outline`` of them."""
        pair = self._open(session_id)
        if pair is None:
            return [], []
        hidden = pair[1].hidden
        nodes = pair[1].beside_plain_calls()
        return nodes, [shared._node_to_outline(n, session_id) for n in nodes if _is_conversation_node(n, hidden)]

    def transcript_shape(self, session_id: str) -> TranscriptOutline:
        """``transcript_outline`` with the plain calls of replies kept as ids only."""
        pair = self._open(session_id)
        if pair is None:
            return TranscriptOutline([], {}, {})
        hidden = pair[1].hidden
        return outline(pair[1].all_nodes(), lambda node: _is_conversation_node(node, hidden), hidden, session_id)

    def transcript_since(self, session_id: str, stamp: int) -> shared.Optional[growing.Since]:
        """The conversation rows any process changed after ``stamp``, as they are now; None for no session."""
        pair = self._open(session_id)
        if pair is None:
            return None
        now, last, nodes, gone = pair[1].changed_since(stamp)
        hidden = pair[1].hidden
        shown = [node for node in nodes if _is_conversation_node(node, hidden)]
        numbers = {node.id: node.seq for node in shown}
        return growing.Since(pair[1].token, now, pair[1].head_id, last, [shared._node_to_outline(node, session_id) for node in shown], numbers,
                             [*gone, *(node.id for node in nodes if node.id not in numbers)])

    def reply_layouts(self, session_id: str, ids) -> dict[str, growing.Layout]:
        """The parts, without content, of those of these nodes that are replies still being written."""
        pair = self._open(session_id)
        return {} if pair is None else growing.layouts(pair[1], ids)

    def reply_growth(self, session_id: str, reply_id: str, stamp: int, start: int, places) -> shared.Optional[growing.Growth]:
        """What a reply still being written gained since ``stamp`` (``reading.growth.growth``)."""
        pair = self._open(session_id)
        return None if pair is None else growing.growth(pair[1], reply_id, stamp, start, places)

    def reply_live_text(self, session_id: str, reply_id: str, after: int) -> tuple[int, dict[int, tuple[str, int]]]:
        """The stamp, and the text still arriving at a reply behind piece ``after`` (``reading.growth.live_text``)."""
        pair = self._open(session_id)
        return (0, {}) if pair is None else growing.live_text(pair[1], reply_id, after)

    def transcript_rows(self, session_id: str, ids, *, texts: bool = True) -> list[dict[str, shared.Any]]:
        """The conversation rows among these ids; a hidden or unknown id is skipped. Without ``texts`` a row
        reads its texts when somebody asks for them."""
        ids = list(ids)

        def found() -> list[shared.Call]:
            pair = self._open(session_id)
            if pair is None:
                return []
            found = pair[1].by_ids(ids)
            hidden = pair[1].hidden
            return [found[id] for id in ids if id in found and _is_conversation_node(found[id], hidden)]

        if not texts:
            return [shared._node_to_outline(n, session_id) for n in found()]
        return [shared._node_to_msg(n, session_id) for n in with_texts(found)]

    def transcript_children(self, session_id: str, parent_id: str, *, texts: bool = True) -> list[dict[str, shared.Any]]:
        """The conversation rows hanging from ``parent_id`` by either edge; ``texts`` as in :meth:`transcript_rows`."""
        def found() -> list[shared.Call]:
            pair = self._open(session_id)
            if pair is None:
                return []
            idx = pair[1]
            hidden = idx.hidden
            ids = dict.fromkeys([*idx.children_by_predecessor.get(parent_id, ()), *idx.children_by_caller.get(parent_id, ())])
            found = idx.by_ids(ids)
            return [found[id] for id in ids if id in found and _is_conversation_node(found[id], hidden)]

        if not texts:
            return [shared._node_to_outline(n, session_id) for n in found()]
        return [shared._node_to_msg(n, session_id) for n in with_texts(found)]

    def get_node(self, session_id: str, node_id: str) -> shared.Optional[shared.Call]:
        """One node of a conversation. Reads nothing else of it."""
        pair = self._open(session_id)
        return None if pair is None else pair[1].nodes_by_id.get(node_id)

    def get_messages_by_id(self, session_id: str, ids: tuple[str, ...] | list[str]) -> list[dict[str, shared.Any]]:
        """These rows as messages, in the order asked; an unknown id is skipped."""
        def found() -> list[shared.Call]:
            pair = self._open(session_id)
            if pair is None:
                return []
            hidden = pair[1].hidden
            found = pair[1].by_ids(ids)
            return [found[row_id] for row_id in ids if row_id in found and row_id not in hidden]

        return [shared._node_to_msg(n, session_id) for n in with_texts(found)]

    @one_reading()
    def history_in_effect(self, session_id: str, head_id: shared.Optional[str] = None) -> list[dict[str, shared.Any]]:
        """What a request on the branch that ends at ``head_id`` reads: the summary in effect first, then the
        messages it does not stand for; without one the whole branch. What it stands for is not read."""
        def found() -> list[shared.Call]:
            pair = self._open(session_id)
            if pair is None:
                return []
            idx = pair[1]
            head = head_id or idx.head_id
            hidden = idx.hidden
            if head and head not in hidden and head in idx.nodes_by_id:
                chain, summary, _first = StoredGraph(idx).in_effect(head)
                if summary is not None:
                    return [summary, *(node for node in chain if (node.metadata or {}).get("display") != "root"
                                       and node.id not in hidden)]
            return self._branch_nodes(session_id, head_id)

        return [(shared._summary_to_msg if is_summary(n) else shared._node_to_msg)(n, session_id) for n in with_texts(found)]

    def get_tool_call_messages(self, session_id: str, function: str) -> list[dict[str, shared.Any]]:
        """Conversation messages for tool calls to ``function`` without materializing every node."""
        pair = self._open(session_id)
        if pair is None:
            return []
        _session_log, idx = pair
        hidden = idx.hidden
        out: list[dict[str, shared.Any]] = []
        for n in idx._select(
                f"SELECT {NODE_ROW} FROM {JOINED} WHERE n.role='code' AND (n.name=? OR typeof(n.attrs)='blob' "
                "OR instr(n.attrs, '\"function\"')) ORDER BY n.n", (function,)):
            meta = n.metadata or {}
            if meta.get("function", n.name if n.is_code() else None) != function \
                    or meta.get("role", "tool" if n.is_code() else None) != "tool":
                continue
            if _is_conversation_node(n, hidden):
                out.append(shared._node_to_msg(n, session_id))
        return out

    def get_messages(self, session_id: str, *, limit: shared.Optional[int] = None) -> list[dict[str, shared.Any]]:
        def found() -> list[shared.Call]:
            pair = self._open(session_id)
            if pair is None:
                return []
            _session_log, idx = pair
            hidden = idx.hidden
            if limit is None:
                return [n for n in idx.all_nodes() if _is_conversation_node(n, hidden)]
            return list(shared.islice((n for n in idx.newest("1") if _is_conversation_node(n, hidden)), limit))[::-1]

        return [shared._node_to_msg(n, session_id) for n in with_texts(found)]
