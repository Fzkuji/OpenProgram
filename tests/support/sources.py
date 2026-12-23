"""What a conversation keeps of the source it follows (``external_import.followed``), for a test to read and to set."""
from __future__ import annotations

import copy
from typing import Any

from openprogram.state.store.session.external_import import bring
from openprogram.state.store.session.external_import.followed import SPACE, Followed, key


def entry_of(store: Any, agent: str, source_id: str) -> dict[str, Any]:
    return Followed(store).entry(agent, source_id)


def entries_of(store: Any, *agents: str) -> dict[str, dict[str, Any]]:
    """Every known source of ``agents``, as its record has it."""
    followed = Followed(store)
    return {key(agent, source_id): followed.entry(agent, source_id) for agent in agents for source_id in followed.all(agent)}


def put_entry(store: Any, session_id: str, agent: str, source_id: str, entry: dict[str, Any]) -> None:
    conversation = store._open(session_id)[0]
    with store._head_file_lock(conversation), conversation.writing() as w:
        w.put(SPACE, key(agent, source_id), {name: value for name, value in entry.items() if name != "session_id"})
    store.catalog.update(conversation.record)


def converted(entry: dict[str, Any], **more: Any) -> dict[str, Any]:
    """An entry as the conversion of an old conversation leaves it: without what tells the turns that were read."""
    kept = ("path", "turns", "last_node_id", "last_message_at", "imported_at", "file_stamp", "open", "engine")
    return {name: value for name, value in {**entry, **more}.items() if name in kept}


def bring_in(store: Any, session: Any, *, at: float, running: bool = False) -> list[dict[str, Any]]:
    """One pass over ``session``, a conversation of another agent as it is read now, last written ``at``."""
    item = bring.Item(session.agent, session.source_id, session.title, session.cwd, at,
                      lambda: copy.deepcopy(session), engine=False)
    return bring.sync([item], store=store, agent_id="main", live={(item.agent, item.id): None} if running else None)
