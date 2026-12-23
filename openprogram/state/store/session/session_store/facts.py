"""Values that need a conversation's messages, kept beside its logs.

The preview line, when a person last wrote, the branches with their size and last
text, and the turns that may wait for memory each need every message. They are
worked out from the whole conversation by the functions that define them, never
adjusted by a change, and written to ``checkpoint/facts.json``.

The file is derived: it can be deleted, and it is replaced whole. It holds while

* every log still has the bytes that were read, as for the fold's checkpoint;
* nothing appended since is a node line, or a line whose CRC fails;
* the session fields the values are made from are the same (``_VIEW_FIELDS``), so
  a rename or a read marker leaves it valid;
* ``context/commits``, which can tell of a merge, has the same commits.

Otherwise it says nothing and the values are worked out again. It is written only
by whoever has just read the conversation from its files, with how far that read
got (``StorageOperations._note_read``): a conversation changed in memory since is
answered and not written, because a value recorded with the wrong positions would
be believed.

docs/reference/design/runtime/session/storage-consistency.html
"""
from __future__ import annotations

import hashlib
import os
import stat
import threading
import time
from collections.abc import Callable, Iterable, Mapping
from typing import Any, Optional
from zlib import crc32

from openprogram.host._platform.filesystem import filesystem_path
from openprogram.state.facts import memory as memory_facts
from ..nodes import read_texts
from . import shared
from .branches import branch_nodes, branch_rows, live_heads
from .messages import _is_conversation_node
from .preview import message_preview
from .storage import is_session_id
from ..files.session_log import (
    _CHECKPOINT_TAIL,
    _CHECKPOINT_VERSION,
    _checkpoint_positions,
    _json_dumps_bytes,
    _json_loads,
    _write_checkpoint,
    AGENT_LOG_DIRECTORY,
    CHECKPOINT_DIRECTORY,
    MAIN_LOG,
    NODE_RECORD_MARKER,
    decode_line,
)

FACTS_CHECKPOINT = "facts.json"

#: Raised whenever a function the values are made by answers differently
#: (``test_conversation_facts.py`` compares their source): files written by the
#: earlier rule are then worked out again.
FACTS_VERSION = 2

#: The session fields a value depends on. ``merged_heads`` and the hidden nodes
#: and heads decide which branches there are; ``branch_refs`` and ``branches``
#: hold their records, and the selected one runs the session's ``agent_id``.
_VIEW_FIELDS = (
    "head_id", "last_node_id", "active_branch_id", "branches", "branch_refs", "merged_heads",
    "rewind_hidden_nodes", "rewind_hidden_heads", "agent_id",
)

#: A folder's time this recent can still be shared by a change to come.
_FOLDER_TIME_SETTLED_NS = 2_000_000_000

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
    """Whether a person typed this message (not a schedule, a hook or the runtime)."""
    if message.get("role") != "user":
        return False
    if message.get("steering"):
        # Typed into a running turn, so it carries that turn's speaker.
        return True
    return (message.get("display") != "runtime" and not message.get("automation")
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


def compute_facts(idx, session_id: str, merged_in_commits: Iterable[str] = ()) -> dict[str, Any]:
    """The facts of a folded conversation.

    ``preview``: the preview line of the latest user message. ``last_person_at``:
    when a person last wrote on the selected branch. ``branches``: ``branch_rows``,
    each with ``messages``, ``chars`` and ``last_text`` of its chain. ``memory``:
    ``state.memory.waiting_turns.waiting_groups`` of the branches memory reads.

    A chain that is broken gives None for what is read from it, not a smaller number.
    """
    from ..reading.text_clip import shorten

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
    rows = branch_rows(idx, set(idx.meta.get("merged_heads") or []) | set(merged_in_commits))
    chains = {row["head_msg_id"]: chain(row["head_msg_id"]) for row in rows}
    for row in rows:
        read = chains[row["head_msg_id"]]
        texts = None if read is None else [message.get("content") for message in read]
        row["messages"] = None if texts is None else len(texts)
        row["chars"] = None if texts is None else sum(len(str(text or "")) for text in texts)
        row["last_text"] = None if texts is None else shorten(next(filter(None, reversed(texts)), ""), 70)

    heads = live_heads(idx.head_id, rows)
    if heads:
        for_memory = [chains[head] if head in chains else chain(head) for head in heads]
    else:
        hidden = set(idx.meta.get("rewind_hidden_nodes") or [])
        for_memory = [messages([node for node in idx.all_nodes() if _is_conversation_node(node, hidden)])]
    facts = {
        "preview": preview,
        "last_person_at": None if selected is None else last_person_at(selected),
        "branches": rows,
        "memory": None if None in for_memory else memory_facts.waiting_groups(for_memory),
    }
    # As the file gives them back, so a stored and a computed answer are the same.
    return _json_loads(_json_dumps_bytes(facts))


# The file


def _view_digest(meta: dict) -> str:
    view = {name: meta.get(name) for name in _VIEW_FIELDS}
    return hashlib.sha256(
        shared.json.dumps(view, sort_keys=True, default=str).encode("utf-8", "surrogatepass")).hexdigest()


def _commits_folder(directory: str | shared.Path) -> str:
    return filesystem_path(os.path.join(directory, "context", "commits"))


def _listed(folder: str) -> list[str]:
    """The names in a folder, none when there is no such folder."""
    try:
        return os.listdir(folder)
    except (FileNotFoundError, NotADirectoryError):
        return []


def _commit_names(folder: str) -> str:
    """The commits there, as a digest. A commit can be written again with more items,
    but its parents, its head and its time, all that tells of a merge, stay.
    A folder that is there and cannot be listed raises ``OSError``."""
    names = sorted(name for name in _listed(folder) if name.endswith(".json"))
    return hashlib.sha256("\n".join(names).encode("utf-8", "surrogatepass")).hexdigest() if names else ""


def commit_names(directory: str | shared.Path) -> str:
    """The commits of the conversation in this folder; empty for none. Raises
    ``OSError`` when they cannot be listed."""
    return _commit_names(_commits_folder(directory))


def commits_signature(directory: shared.Path) -> Optional[list]:
    """The commits of a conversation: the folder's time once it is settled, and their
    names. None when they cannot be listed."""
    folder = _commits_folder(directory)
    try:
        changed_at = os.stat(folder).st_mtime_ns
    except OSError:
        return [0, ""]
    settled = shared.time.time_ns() - changed_at > _FOLDER_TIME_SETTLED_NS
    try:
        return [changed_at if settled else 0, _commit_names(folder)]
    except OSError:
        return None


def _same_commits(directory: str, signature: Any) -> bool:
    if not isinstance(signature, list) or len(signature) != 2:
        return False
    folder = _commits_folder(directory)
    try:
        if signature[0] and os.stat(folder).st_mtime_ns == signature[0]:
            return True
    except OSError:
        pass
    try:
        return _commit_names(folder) == signature[1]
    except OSError:
        return False


def _appended(directory: str, stored: Any) -> Optional[bool]:
    """Whether the logs grew past the stored positions; None when what was read is
    no longer there or the messages may have changed.

    The bytes before each position are compared as ``_restored_positions`` does,
    in the same open that reads what follows. A line with no end yet is still being
    written: a fold does not read it either.
    """
    if not isinstance(stored, dict) or not stored:
        return None
    grown = False
    try:
        agents = [f"{AGENT_LOG_DIRECTORY}/{name}" for name in _listed(
            filesystem_path(os.path.join(directory, AGENT_LOG_DIRECTORY))) if name.endswith(".jsonl")]
    except OSError:
        return None  # A log no position is known of may be there.
    for name in {MAIN_LOG, *agents, *stored}:
        try:
            offset, _inode, damaged, tail = stored.get(name) or (0, 0, False, "")
            with open(filesystem_path(os.path.join(directory, name)), "rb") as handle:
                size = os.fstat(handle.fileno()).st_size
                before = min(offset, _CHECKPOINT_TAIL)
                handle.seek(offset - before)
                if damaged or size < offset or handle.read(before).hex() != tail:
                    return None
                if size == offset:
                    continue
                for line in handle:
                    if not line.endswith(b"\n"):
                        break
                    if NODE_RECORD_MARKER in line or decode_line(line[:-1]) is None:
                        return None
                    grown = True
        except FileNotFoundError:
            if name in stored:
                return None
        except (OSError, TypeError, ValueError):
            return None
    return grown


def read_facts(directory: str) -> Optional[dict[str, Any]]:
    """The stored facts of the conversation in this folder, or None unless they hold now."""
    from openprogram.state.store.snapshot.checkpoint import CheckpointStore

    try:
        with open(filesystem_path(os.path.join(directory, CHECKPOINT_DIRECTORY, FACTS_CHECKPOINT)), "rb") as handle:
            content = decode_line(handle.read())
    except OSError:
        return None
    if (not isinstance(content, dict) or content.get("version") != _CHECKPOINT_VERSION
            or content.get("facts_version") != FACTS_VERSION):
        return None
    grown = _appended(directory, content.get("positions"))
    if grown is None or (grown and _view_digest(shared.SessionLog(directory).read_meta()) != content.get("view")):
        return None
    if not _same_commits(directory, content.get("commits")):
        return None
    if CheckpointStore(directory).has_unfinished_rewind():
        return None  # Opening the conversation finishes the rewind first.
    return content.get("facts")


def _write_facts(log: shared.SessionLog, positions: dict, meta: dict, commits: list, facts: dict) -> None:
    for path, position in positions.items():
        try:
            info = os.stat(filesystem_path(path))
        except OSError:
            return
        if info.st_ino != position.inode or info.st_size < position.offset:
            return  # Replaced since it was read.
    covered = _checkpoint_positions(log.path, positions)
    if not covered:
        return
    content = {
        "version": _CHECKPOINT_VERSION, "facts_version": FACTS_VERSION, "positions": covered,
        "view": _view_digest(meta), "commits": commits, "facts": facts,
    }
    # The same CRC a log line ends with: a damaged file must not be read as facts.
    content["crc"] = f"{crc32(_json_dumps_bytes(content)[:-1]) & 0xFFFFFFFF:08x}"
    _write_checkpoint(log.path, FACTS_CHECKPOINT, content)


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


def _is_folder(directory: str) -> bool:
    """Whether a folder is there, and not a link to one, which no session is read through."""
    try:
        return stat.S_ISDIR(os.lstat(filesystem_path(directory)).st_mode)
    except OSError:
        return False


class FactsOperations:
    def _stored_facts(self, session_id: str, locations: Mapping[str, str]) -> Optional[dict[str, Any]]:
        """The conversation's facts from its file, or None unless they hold now.

        A folder is looked for again when its recorded location (``locations``)
        changed: the folder a conversation was moved from can stay behind with a
        file that still agrees with its own logs.
        """
        if not is_session_id(session_id):
            return None
        recorded = locations.get(session_id)
        known = self._facts_folders.get(session_id)
        directory = known[1] if known is not None and known[0] == recorded else None
        if directory is None or not _is_folder(directory):
            try:
                directory = str(self._session_dir(session_id))
            except shared.SessionPlacementError:
                return None
            if not _is_folder(directory):
                return None
            self._facts_folders[session_id] = (recorded, directory)
        return read_facts(directory)

    def conversation_facts(self, session_id: str) -> Optional[dict[str, Any]]:
        """The facts of one conversation (``compute_facts``); None for no conversation.

        Read from their file while they hold. Otherwise the conversation is read,
        without leaving it in memory, and the file is written again.
        """
        stored = self._stored_facts(session_id, self._load_locations())
        if stored is not None:
            return stored
        # Forgotten again before the lock is free: a writer that waited for it
        # must not go on with an index the next reader no longer finds.
        with self._session_lock(session_id), self.passing_through(session_id):
            pair = self._open(session_id)
            if pair is None:
                return None
            log, idx = pair
            # Before the commits are read: one added meanwhile makes the file stale.
            commits = commits_signature(log.path)
            merged, complete = self._read_merged_in_commits(session_id)
            facts = compute_facts(idx, session_id, merged)
            read = self._as_read.get(log)
            if complete and commits is not None and read is not None and read[0] == log.path:
                _write_facts(log, read[1], idx.meta, commits, facts)
            return facts

    def facts_for(
        self, session_ids: Iterable[str], wait: float = MAX_WAIT_SECONDS,
    ) -> dict[str, Optional[dict[str, Any]]]:
        """The facts of many conversations, None for those not known in time.

        Each is read from its file. The ones whose file does not hold are worked
        out for at most ``wait`` seconds (never more than ``MAX_WAIT_SECONDS``);
        with 0 no messages are read.
        """
        locations = self._load_locations()
        facts = {session_id: self._stored_facts(session_id, locations) for session_id in session_ids}
        missing = [session_id for session_id, known in facts.items() if known is None]
        wait = min(wait, MAX_WAIT_SECONDS)
        if missing and wait > 0:
            try:
                refreshed = (_refresher or _refresh_here)(self, missing, wait)
            except Exception:
                # The others are known, and a list that shows them must not fail.
                shared._log.warning("the facts of %d conversations were not refreshed", len(missing), exc_info=True)
                refreshed = {}
            locations = self._load_locations()
            for session_id in missing:
                facts[session_id] = (refreshed[session_id] if session_id in refreshed
                                     else self._stored_facts(session_id, locations))
        return facts


__all__ = [
    "FACTS_CHECKPOINT", "FACTS_VERSION", "FactsOperations", "MAX_WAIT_SECONDS", "commits_signature",
    "compute_facts", "last_person_at", "read_facts", "set_facts_refresher", "written_by_a_person",
]
