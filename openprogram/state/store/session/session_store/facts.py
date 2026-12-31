"""Values that need a conversation's messages, kept beside its record.

The preview line, when a person last wrote, the branches with their size and last
text, and the turns that may wait for memory each need every message. They are
worked out from the whole conversation by the functions that define them, never
adjusted by a change, and written to ``facts.json`` in the conversation's folder.

The file is derived: it can be deleted, and it is replaced whole. It holds while

* the record has the stamp it was made at, or no node changed since;
* the session fields the values are made from are the same (``_VIEW_FIELDS``), so
  a rename or a read marker leaves it valid.

Otherwise it says nothing and the values are worked out again. The stamps come
from the catalog, so asking for many conversations opens none that is unchanged.

docs/reference/design/runtime/session/conversation-catalog.html
"""
from __future__ import annotations

import hashlib
import os
import threading
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from typing import Any, Optional
from zlib import crc32

from openprogram.host._platform.filesystem import read_json_or_none
from openprogram.state.facts import memory as memory_facts
from openprogram.state.store.record.packing import dumps
from ..conversation import Conversation, plain_json
from ..nodes import read_texts
from . import shared
from .branches import branch_nodes, branch_rows, live_heads
from .messages import _is_conversation_node
from .preview import message_preview
from .storage import StoreError, is_session_id

FACTS_FILE = "facts.json"

#: Raised whenever a function the values are made by answers differently
#: (``test_conversation_facts.py`` compares their source): files written by the
#: earlier rule are then worked out again.
FACTS_VERSION = 9

#: The session fields a value depends on. ``merged_heads`` decides which branches there are; ``branch_refs`` and
#: ``branches`` hold their records, and the selected one runs the session's ``agent_id``. What a rewind withdrew is a
#: change of nodes.
_VIEW_FIELDS = (
    "head_id", "last_node_id", "active_branch_id", "branches", "branch_refs", "merged_heads",
    "agent_id",
)

#: The longest one ``facts_for`` waits for values that must be worked out.
MAX_WAIT_SECONDS = 1.0

#: ``refresh(store, session_ids, wait)`` brings the files of these conversations
#: up to date for at most ``wait`` seconds and may return the values it has. The
#: Worker sets one that asks another process; None works them out in this one.
FactsRefresher = Callable[[Any, list[str], float], Mapping[str, Optional[dict]]]
_refresher: Optional[FactsRefresher] = None


def set_facts_refresher(refresher: Optional[FactsRefresher]) -> None:
    """Replace what brings facts up to date for ``facts_for``; None restores the default."""
    global _refresher
    _refresher = refresher


# The values


def written_by_a_person(message: dict[str, Any]) -> bool:
    """Whether a person typed this message, or said it to Live Control (not a schedule, a hook or the runtime)."""
    if message.get("role") != "user":
        return False
    if message.get("steering"):
        # Typed into a running turn, so it carries that turn's speaker.
        return True
    return (message.get("display") != "runtime" and message.get("automation") in (None, "", "live_control")
            and message.get("speaker_kind") != "runtime")


def last_person_at(chain: list[dict[str, Any]]) -> float:
    """When a person last wrote in this chain of messages; 0.0 for never."""
    for message in reversed(chain):
        if written_by_a_person(message):
            at = message.get("timestamp") or message.get("created_at") or 0
            try:
                return float(at)
            except (TypeError, ValueError):
                return 0.0
    return 0.0


def last_text(messages: Sequence[Mapping[str, Any]]) -> tuple[str, str]:
    """The newest words of a chain of messages on one line, for a reader of English and of Chinese."""
    from openprogram.state.messages.failure_text import words_of
    from ..reading.text_clip import shorten

    said = (words_of(message, message.get("content")) for message in reversed(messages))
    en, zh = next((pair for pair in said if pair[0]), ("", ""))
    return shorten(en, 70), shorten(zh, 70)


def compute_facts(idx, session_id: str) -> dict[str, Any]:
    """The facts of a folded conversation.

    ``preview``: the preview line of the latest user message. ``last_person_at``:
    when a person last wrote on the selected branch. ``branches``: ``branch_rows``,
    each with ``messages``, ``chars`` and the English :func:`last_text` of its chain. ``memory``:
    ``state.memory.waiting_turns.waiting_groups`` of the branches memory reads.

    A chain that is broken gives None for what is read from it, not a smaller number.
    """
    rendered: dict[str, dict[str, Any]] = {}

    def messages(nodes: Iterable) -> list[dict[str, Any]]:
        read_texts(node for node in nodes if node.id not in rendered)
        for node in nodes:
            if node.id not in rendered:
                rendered[node.id] = shared._node_to_msg(node, session_id)
        return [rendered[node.id] for node in nodes]

    def chain(head: Optional[str]) -> Optional[list[dict[str, Any]]]:
        shared.time.sleep(0)  # Another thread's turn between two long branches.
        try:
            return messages(branch_nodes(idx, session_id, head))
        except shared.BrokenPredecessorChainError:
            return None

    preview = next((message_preview(str(node.output)) for node in reversed(idx.all_nodes())
                    if node.role == shared.ROLE_USER and node.output), "")
    selected = chain(None)
    rows = branch_rows(idx, set(idx.meta.get("merged_heads") or []))
    chains = {row["head_msg_id"]: chain(row["head_msg_id"]) for row in rows}
    for row in rows:
        read = chains[row["head_msg_id"]]
        texts = None if read is None else [message.get("content") for message in read]
        row["messages"] = None if texts is None else len(texts)
        row["chars"] = None if texts is None else sum(len(str(text or "")) for text in texts)
        row["last_text"] = None if read is None else last_text(read)[0]

    # Align memory waiting-turn counts with the writer's active-branch-only
    # rule so abandoned sibling/retry forks never cause phantom pending turns.
    # If the selected head ends in a scheduled run, fall back to the newest
    # non-scheduled live branch (matching writing._eligible_session_branches).
    def _is_scheduled(branch_msgs: list[dict[str, Any]]) -> bool:
        last_user = next(
            (row for row in reversed(branch_msgs) if row.get("role") == "user"),
            None,
        )
        return last_user is not None and last_user.get("source") == "scheduler"

    if idx.head_id:
        primary = chains[idx.head_id] if idx.head_id in chains else selected
        if primary is not None and _is_scheduled(primary):
            chosen = None
            broken = False
            for tip in live_heads(None, rows):
                if tip == idx.head_id:
                    continue
                alt = chains[tip] if tip in chains else chain(tip)
                if alt is None:
                    broken = True
                    break
                if alt and not _is_scheduled(alt):
                    chosen = alt
                    break
            if broken:
                for_memory = [None]
            elif chosen is not None:
                for_memory = [chosen]
            else:
                for_memory = []
        else:
            for_memory = [primary]
    elif selected is not None:
        for_memory = [selected]
    else:
        hidden = idx.hidden
        for_memory = [messages([node for node in idx.all_nodes() if _is_conversation_node(node, hidden)])]
    facts = {
        "preview": preview,
        "last_person_at": None if selected is None else last_person_at(selected),
        "branches": rows,
        "memory": None if None in for_memory else memory_facts.waiting_groups(for_memory),
    }
    # As the file gives them back, so a stored and a computed answer are the same.
    return plain_json(facts)


# The file


def _view_digest(meta: dict) -> str:
    view = {name: meta.get(name) for name in _VIEW_FIELDS}
    return hashlib.sha256(
        shared.json.dumps(view, sort_keys=True, default=str).encode("utf-8", "surrogatepass")).hexdigest()


# Bringing them up to date


def _refresh_here(store: Any, session_ids: list[str], wait: float) -> dict[str, Optional[dict]]:
    """Work the facts out on a thread of this process, one call at a time.

    The conversation being read when the time is over is finished, so its file is
    there for the next call; the ones after it are left.
    """
    deadline = time.monotonic() + wait
    found: dict[str, Optional[dict]] = {}

    def work() -> None:
        if not store._facts_refresh_lock.acquire(timeout=max(0.0, deadline - time.monotonic())):
            return
        try:
            for session_id in session_ids:
                if time.monotonic() >= deadline:
                    return
                try:
                    found[session_id] = store.conversation_facts(session_id)
                except Exception:
                    shared._log.warning("the facts of %s were not worked out", session_id, exc_info=True)
        finally:
            store._facts_refresh_lock.release()

    thread = threading.Thread(target=work, name="openprogram-conversation-facts", daemon=True)
    try:
        thread.start()
    except RuntimeError:
        return {}  # No thread to be had: the next call tries again.
    thread.join(wait)
    return dict(found)


def _stamps(conversation: Conversation) -> tuple[list[int], int]:
    """The stamp of the last change of a node with the pieces of text still arriving,
    which are no change of a node, and the stamp of the last change of anything."""
    nodes = conversation.ask(lambda db: db.execute(
        "SELECT coalesce((SELECT max(changed) FROM node), 0), (SELECT count(*) FROM stream)").fetchone())
    return list(nodes), conversation.stamp()


class FactsOperations:
    def _stored_facts(self, session_id: str, stamp: Optional[int] = None) -> Optional[dict[str, Any]]:
        """The conversation's facts from its file, or None unless they hold now.

        ``stamp`` is what the catalog knows of a conversation at rest: with
        the one the file was made at, the record is not asked.
        """
        if not is_session_id(session_id):
            return None
        content = read_json_or_none(self._session_dir(session_id) / FACTS_FILE)
        if not isinstance(content, dict) or content.get("version") != FACTS_VERSION \
                or content.pop("crc", None) != crc32(dumps(content).encode()):
            return None
        if stamp is None or stamp != content.get("stamp"):
            try:
                pair = self._open(session_id)
            except (StoreError, shared.UnfinishedRewindError):
                return None
            if pair is None:
                return None
            nodes, _stamp = _stamps(pair[1])
            if nodes != content.get("nodes") or _view_digest(pair[1].read_meta()) != content.get("view"):
                return None
        return content.get("facts")

    def conversation_facts(self, session_id: str) -> Optional[dict[str, Any]]:
        """The facts of one conversation (``compute_facts``); None for no conversation.

        Read from their file while they hold. Otherwise the conversation is
        read, and the file is written again.
        """
        stored = self._stored_facts(session_id)
        if stored is not None:
            return stored
        pair = self._open(session_id)
        if pair is None:
            return None
        conversation = pair[1]
        # Both before the messages are read: what is written meanwhile makes the file stale.
        nodes, stamp = _stamps(conversation)
        view = _view_digest(conversation.read_meta())
        facts = compute_facts(conversation, session_id)
        content = {"version": FACTS_VERSION, "stamp": stamp, "nodes": nodes, "view": view, "facts": facts}
        content["crc"] = crc32(dumps(content).encode())
        try:
            shared.atomic_write_text(conversation.path / FACTS_FILE, dumps(content))
        except OSError:
            shared._log.warning("the facts of %s were not written", session_id, exc_info=True)
        return facts

    def facts_for(
        self, session_ids: Iterable[str], wait: float = MAX_WAIT_SECONDS,
    ) -> dict[str, Optional[dict[str, Any]]]:
        """The facts of many conversations, None for those not known in time.

        Each is read from its file. The ones whose file does not hold are worked
        out for at most ``wait`` seconds (never more than ``MAX_WAIT_SECONDS``);
        with 0 no messages are read.
        """
        stamps = self.catalog.stamps(at_rest=True)
        facts = {session_id: self._stored_facts(session_id, stamps.get(session_id)) for session_id in session_ids}
        missing = [session_id for session_id, known in facts.items() if known is None]
        wait = min(wait, MAX_WAIT_SECONDS)
        if missing and wait > 0:
            try:
                refreshed = (_refresher or _refresh_here)(self, missing, wait)
            except Exception:
                # The others are known, and a list that shows them must not fail.
                shared._log.warning("the facts of %d conversations were not refreshed", len(missing), exc_info=True)
                refreshed = {}
            for session_id in missing:
                facts[session_id] = (refreshed[session_id] if session_id in refreshed
                                     else self._stored_facts(session_id))
        return facts


__all__ = [
    "FACTS_FILE", "FACTS_VERSION", "FactsOperations", "MAX_WAIT_SECONDS", "compute_facts", "last_person_at",
    "last_text", "set_facts_refresher", "written_by_a_person",
]
