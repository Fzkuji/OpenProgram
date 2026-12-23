"""Conversations for tests of what reads one without a ``SessionStore``."""
from __future__ import annotations

import functools
import re
import tempfile
from collections import Counter
from collections.abc import Iterable
from pathlib import Path
from typing import Any


def keep_conversation(state: Path, session_id: str, **fields: Any) -> Path:
    """Write one with these fields under the state directory ``state``; its folder."""
    from openprogram.state.store.session.session_store import SessionStore

    store = SessionStore(state / "projects")
    if store._open(session_id) is None:
        store.create_session(session_id, "main", **fields)
    else:
        store.update_session(session_id, **fields)
    return store._session_dir(session_id)


def use_state(monkeypatch: Any, state: Path) -> Any:
    """Have projects and conversations of this test under ``state``; the store."""
    from openprogram.state.store.session import session_store

    monkeypatch.setattr("openprogram.state.paths.get_state_dir", lambda: state)
    store = session_store.SessionStore(state / "projects")
    monkeypatch.setattr(session_store, "default_store", lambda: store)
    return store


def save_projects(*projects: dict[str, Any]) -> None:
    """Write the file of each of these projects."""
    from openprogram.state.store.project import registry

    with registry.changing():
        for project in projects:
            registry.save(project)


def put_in_project(session_id: str, project_id: str) -> None:
    """Have a conversation of the current store name this project, and make it when it is not there."""
    from openprogram.state.store.current import current_store

    store = current_store()
    if store.is_created(session_id):
        store.update_session(session_id, project_id=project_id)
    else:
        store.create_session(session_id, "main")
        store.update_session(session_id, project_id=project_id)


def writes_since(conversation: Any, stamp: int) -> int:
    """How many transactions changed the conversation after ``stamp``."""
    return conversation.ask(lambda db: db.execute(
        "SELECT count(DISTINCT changed) FROM (SELECT changed FROM node UNION ALL SELECT changed FROM item)"
        " WHERE changed>?", (stamp,)).fetchone()[0])


def conversations_read(monkeypatch: Any) -> list[str]:
    """The conversations whose messages this process reads from now on: every node, or a branch of them.
    A single node, such as the head, and the fields are not that."""
    from openprogram.state.store.session.conversation import Conversation

    read: list[str] = []
    whole, branch = Conversation.nodes_by_seq.fget, Conversation.get_branch
    assert whole is not None
    monkeypatch.setattr(Conversation, "nodes_by_seq", property(
        lambda self: read.append(self.session_id) or whole(self)))
    monkeypatch.setattr(Conversation, "get_branch", lambda self, *args, **kwargs: (
        read.append(self.session_id), branch(self, *args, **kwargs))[1])
    return read


def bytes_written(monkeypatch: Any) -> Counter[str]:
    """What this process writes into records from now on: the bytes of the values by table, those of ``item``
    by space, and for the fields of the conversation by name."""
    from openprogram.state.store.record.write import Write

    written: Counter[str] = Counter()
    sql, rows = Write.sql, Write.rows

    def weigh(table: str, values: Iterable[Any]) -> None:
        values = list(values)
        name = table
        if table == "item":
            name = f"item field {values[1]}" if values[0] == "field" else f"item {values[0]}"
        written[name] += sum(len(value.encode() if isinstance(value, str) else value) for value in values
                             if isinstance(value, (str, bytes)))

    def weighed_sql(self: Write, statement: str, values: Any = ()) -> Any:
        if found := re.match(r"(?:INSERT(?: OR \w+)? INTO|UPDATE) (\w+)", statement):
            weigh(found[1], values)
        return sql(self, statement, values)

    def weighed_rows(self: Write, table: str, found: Iterable[Any]) -> Any:
        found = list(found)
        for row in found:
            weigh(table, row)
        return rows(self, table, found)

    monkeypatch.setattr(Write, "sql", weighed_sql)
    monkeypatch.setattr(Write, "rows", weighed_rows)
    return written


def loose_conversation() -> Any:
    """An empty conversation of its own, for a test of what reads the nodes it is given."""
    from openprogram.state.store.record import open_record

    folder = tempfile.TemporaryDirectory(prefix="conversation-")
    found = _loose()(open_record("s", create=True, root=folder.name), "s")
    found.folder = folder
    return found


@functools.cache
def _loose():
    from openprogram.state.store.session.conversation import Conversation

    class LooseConversation(Conversation):
        folder: Any = None
        again = 0

        def append(self, node: Any, *, predecessor: str | None = None, caller: str | None = None) -> None:
            node.predecessor, node.caller = predecessor, caller or ""
            with self.writing(durable=False):
                self.add(node)

        def take_meta(self, meta: dict[str, Any]) -> None:
            with self.writing(durable=False):
                self.write_meta(meta)

        @property
        def token(self) -> str:
            """Tells another file from this one; ``again`` counts how often it was replaced."""
            return f"{super().token}{self.again or ''}"

    return LooseConversation


def graph_of(nodes: Iterable[Any]) -> Any:
    """The graph of nodes a test wrote down, as ``Call`` or as rows with some of its fields."""
    from openprogram.state.store.session.nodes import Call, Graph

    fields = Call.__dataclass_fields__
    return Graph.of(node if not isinstance(node, dict) else Call(**{
        "seq": at, "role": "code", **{key: value for key, value in node.items() if key in fields}}) for at, node in enumerate(nodes))


class HeldStore:
    """What a store of a test, which has only ``get_nodes`` and ``get_branch``, answers beside them."""

    def graph(self, session_id: str) -> Any:
        return graph_of(self.get_nodes(session_id) if hasattr(self, "get_nodes") else ())

    def history_in_effect(self, session_id: str, head_id: str | None = None) -> list[dict[str, Any]]:
        return self.get_branch(session_id, head_id)

    def get_node(self, session_id: str, node_id: str) -> Any:
        return self.graph(session_id).nodes.get(node_id)

    def get_branch_ids(self, session_id: str, head_id: str | None = None) -> list[str]:
        return [row["id"] for row in self.get_branch(session_id, head_id) if row.get("id")]
