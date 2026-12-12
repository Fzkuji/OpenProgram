"""A conversation's execution scope is worked out once per change to its tables."""
from __future__ import annotations

import threading
from types import SimpleNamespace

from openprogram.runtime.execution import conversation_scope
from openprogram.runtime.execution.conversation_scope import conversation_execution_scope


class _Tables:
    def __init__(self):
        self.lock = threading.RLock()
        self.changes = {table: 0 for table in conversation_scope._SCOPE_TABLES}
        self.asked = []

    def ensure_session(self, session_id):
        self.asked.append(session_id)


class _Connection:
    def __init__(self, store):
        self.store = store

    def rows(self, table, **_):
        return [dict(row) for row in self.store.data[table]]

    def close(self):
        pass


class _Store:
    def __init__(self):
        self.tables = _Tables()
        self.data = {table: [] for table in conversation_scope._SCOPE_TABLES}
        self.reads = 0

    def _connect(self):
        self.reads += 1
        return _Connection(self)

    @staticmethod
    def _record(row):
        return SimpleNamespace(**row)

    def add(self, execution_id, session_id, parent=None):
        self.data["executions"].append(
            {"execution_id": execution_id, "session_id": session_id, "parent_execution_id": parent})
        self.tables.changes["executions"] += 1


def _ids(scope):
    return sorted(item.execution_id for item in scope[0])


def test_the_scope_is_read_once_until_a_table_changes():
    store = _Store()
    store.add("a", "s1")
    store.add("b", "s2", parent="a")
    store.add("c", "other")

    first = conversation_execution_scope(store, "s1")
    again = conversation_execution_scope(store, "s1")

    assert _ids(first) == _ids(again) == ["a", "b"]
    assert store.reads == 1
    # The session is still asked for each time, so it stays loaded.
    assert store.tables.asked == ["s1", "s1"]

    store.add("d", "s3", parent="b")
    assert _ids(conversation_execution_scope(store, "s1")) == ["a", "b", "d"]
    assert store.reads == 2


def test_a_callers_change_to_the_parents_does_not_reach_the_kept_answer():
    store = _Store()
    store.add("a", "s1")
    store.add("b", "s1", parent="a")

    _, parents = conversation_execution_scope(store, "s1")
    parents.clear()

    assert conversation_execution_scope(store, "s1")[1] == {"a": None, "b": "a"}


def test_each_conversation_and_store_has_its_own_answer():
    one, two = _Store(), _Store()
    one.add("a", "s1")
    two.add("z", "s1")
    one.add("b", "s2")

    assert _ids(conversation_execution_scope(one, "s1")) == ["a"]
    assert _ids(conversation_execution_scope(two, "s1")) == ["z"]
    assert _ids(conversation_execution_scope(one, "s2")) == ["b"]
    assert _ids(conversation_execution_scope(one, "s1")) == ["a"]
    assert (one.reads, two.reads) == (2, 1)


def test_a_store_without_change_counts_is_read_every_time():
    store = _Store()
    store.add("a", "s1")
    del store.tables.changes

    conversation_execution_scope(store, "s1")
    conversation_execution_scope(store, "s1")

    assert store.reads == 2
