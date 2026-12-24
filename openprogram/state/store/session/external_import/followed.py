"""Which conversation here follows which one of another agent, and how far it has come.

A conversation names what it follows in its record: space ``source``, key
``<agent>:<id>``, written in the transaction that writes what it says. The
value is the entry of that source:

* the position (``shown``) and ``node``, ``next``: the number of the message the
  last turn is, and of the next one written (``writer``),
* ``last_node_id``: the last reply of the source here, ``own``: the last of its
  turns that ran here,
* ``path``, ``title``, ``file_stamp``, ``last_message_at``: what its app said
  when it was read, so that one that stands as it did is not read,
* ``open``: its last turn was still being answered, ``engine``: a turn of this
  conversation ran in it, so that it did not come in from its app.

The catalog lists every source by its key, also those of conversations the
owner deleted (their marks in ``.deleted`` name them) and those that were looked
at and left out. It may be behind the record while a reply is still being
written; the record counts.
"""
from __future__ import annotations

import uuid
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import Any, Optional

from openprogram.state.store.record import old_form, old_imports
from openprogram.state.store.record.database import Damaged, Deleted, NeedsNewer
from openprogram.state.store.record.record import conversations_root, open_record
from openprogram.state.store.session.record_nodes import ROOT

from .model import agent_of
from .reading import Wanted

SPACE = "source"
#: Ids of imported conversations are made in this namespace.
_CONVERSATIONS = uuid.UUID("6f1c3d2e-8a47-5b19-9c0e-2d4f7a8b1e53")


def key(agent: str, source_id: str) -> str:
    return f"{agent}:{source_id}"


def session_id_for(agent: str, source_id: str, after: Optional[str] = None) -> str:
    """The id of the conversation a source is imported into: the same each time it is made.

    ``after`` is the conversation the source went to before (rewound, or gone),
    so a second one for the same source has an id of its own.
    """
    name = key(agent, source_id) if not after else f"{key(agent, source_id)} after {after}"
    return f"local_{uuid.uuid5(_CONVERSATIONS, name)}"


class Followed:
    """The sources known in one store; without one, in the owner's. Reads only, but for :meth:`leave_out`."""

    def __init__(self, store: Any = None) -> None:
        self._store = store
        #: The conversation each source was last found in, so that the catalog is asked once for one followed all
        #: the time. Not one that only runs in it (``engine``): another conversation can still take that.
        self._found: dict[str, str] = {}

    @property
    def catalog(self) -> Any:
        if self._store is not None:
            return self._store.catalog
        from openprogram.state.store.catalog.catalog import open_catalog
        return open_catalog(conversations_root())

    def listed(self, agent: str, source_id: str) -> dict[str, Any]:
        """The entry as the catalog has it, ``{}`` for a source nobody looked at: with the conversation as
        ``session_id``, ``deleted`` where the owner deleted that, and ``empty`` where it was left out."""
        return _entry(self.catalog.source(key(agent, source_id)))

    def entry(self, agent: str, source_id: str) -> dict[str, Any]:
        """The entry as the record of the conversation has it. :class:`old_form.StillOld` while that has none."""
        name = key(agent, source_id)
        if (session_id := self._found.pop(name, None)) is not None:
            with suppress(FileNotFoundError, Deleted, Damaged, NeedsNewer):
                if found := open_record(session_id, root=self.catalog.root).item(SPACE, name):
                    self._found[name] = session_id
                    return {**found, "session_id": session_id}
        entry = self.listed(agent, source_id)
        if entry.get("deleted"):
            return entry
        if not entry and (follower := old_imports.follower_of(Path(self.catalog.root), name)) is not None:
            raise old_form.StillOld(follower, "this conversation of another app goes on in it")
        # A catalog that was lost knows it again only after a comparison; its conversation can still be named.
        session_id = entry.get("session_id") or (session_id_for(agent, source_id) if not entry else None)
        if not session_id:
            return entry
        try:
            found = open_record(session_id, root=self.catalog.root).item(SPACE, name)
        except (FileNotFoundError, Deleted):
            return {"session_id": session_id, "gone": True} if entry else {}
        except (Damaged, NeedsNewer):
            return entry
        if found and not found.get("engine"):
            self._found[name] = session_id
        return {**(found or {}), "session_id": session_id} if entry or found else {}

    def all(self, agent: str) -> dict[str, dict[str, Any]]:
        """Every known source of one agent, by its id, as :meth:`listed`."""
        return {name.partition(":")[2]: _entry(source) for name, source in self.catalog.sources(agent).items()}

    def conversations_of(self, source_id: str) -> list[str]:
        """The conversations that follow, or followed, a source with this id, of whichever agent. Case does not count."""
        return self.catalog.conversations_from(source_id)

    def leave_out(self, agent: str, source_id: str, facts: dict[str, Any]) -> None:
        """Note that a source was looked at and has nothing to bring in, and what tells that it changed since."""
        self.catalog.leave_out(key(agent, source_id), {"empty": True, **facts})

    def of(self, session_id: str) -> list[tuple[str, str]]:
        """What a conversation follows, as agent and id."""
        try:
            found = open_record(session_id, root=self.catalog.root).items(SPACE)
        except (FileNotFoundError, Deleted, Damaged, NeedsNewer):
            return []
        return [(agent, source_id) for agent, _, source_id in (name.partition(":") for name in found)]


def _entry(source: Any) -> dict[str, Any]:
    if source is None:
        return {}
    facts = dict(source.facts) if isinstance(source.facts, dict) else {}
    if source.fate == "left_out":
        return facts
    return {**facts, "session_id": source.conversation, **({"deleted": True} if source.fate == "deleted" else {})}


def is_deleted(store: Any, session_id: str) -> bool:
    """Whether the owner deleted this conversation here: its app still has it, and it is not brought back."""
    from openprogram.state.store.session.files.placement import is_deleted as marked

    root = getattr(store, "root_path", None)
    return root is not None and marked(Path(root), session_id)


def went_on_here(store: Any, session_id: str) -> bool:
    """Whether a message or a reply of this conversation did not come from its source."""
    pair = store._open(session_id)
    return pair is not None and any(
        node.id != ROOT and (node.metadata or {}).get("source") != "import"
        for node in pair[0].newest("n.role<>'code'"))


@contextmanager
def runs_in(store: Any, session_id: str, provider: str, thread: Optional[str]) -> Iterator[None]:
    """One write of a conversation whose turn runs in the session ``thread`` of ``provider``'s agent: it is
    named among its sources, so that it is not brought in a second time, also once this one was deleted."""
    agent = agent_of(provider)
    pair = store._open(session_id, create_if_missing=True) if thread and agent and hasattr(store, "_open") else None
    if pair is None:
        yield
        return
    with store._head_file_lock(pair[0]), pair[0].writing() as w:
        if w.get(SPACE, key(str(agent), str(thread))) is None:
            w.put(SPACE, key(str(agent), str(thread)), {"engine": True})
        yield


def new_id(store: Any, agent: str, source_id: str, after: Optional[str] = None) -> str:
    """The id for a conversation made of a source: one that no conversation here has.

    Raises :class:`Wanted` when one made of this source has it: another process brought it in since the
    caller looked, and what is new goes there.
    """
    session_id = session_id_for(agent, source_id, after)
    while store.is_created(session_id):
        if open_record(session_id, root=store.conversations_path).item(SPACE, key(agent, source_id)) is not None:
            raise Wanted()
        session_id = session_id_for(agent, source_id, session_id)
    return session_id


__all__ = ["Followed", "SPACE", "is_deleted", "key", "new_id", "runs_in", "session_id_for", "went_on_here"]
