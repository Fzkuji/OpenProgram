"""The comparison of an old conversation with its record finds each kind of change, and nothing in an unchanged one."""
from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from openprogram.operations.convert_records import comparison, old_log, writing
from openprogram.operations.convert_records.old_files import OldFiles
from openprogram.operations.convert_records.old_view import OldView
from openprogram.operations.convert_records.settle import settle
from openprogram.state.store.record import Record
from tests.support.old_conversations import READ, folder

IDS = list(json.loads(READ.read_text(encoding="utf-8")))


def converted(state: Path, id: str) -> tuple[OldView, Record]:
    view = OldView(old_log.read(folder(state, id)), id)
    settle(view)
    record = Record(state / "conversations" / id, session_id=id, create=True)
    writing.write(view, record, OldFiles(folder(state, id)))
    return view, record


@pytest.mark.parametrize("id", IDS)
def test_an_unchanged_record_does_not_differ(state: Path, id: str) -> None:
    view, record = converted(state, id)
    assert comparison.differences(view, record) == {}


def _sql(statement: str) -> Callable[[Record], None]:
    def change(record: Record) -> None:
        with record.write() as w:       # the record itself refuses most of these changes
            for name, in w.sql("SELECT name FROM sqlite_master WHERE type='trigger'").fetchall():
                w.sql(f"DROP TRIGGER {name}")
            assert w.sql(statement).rowcount == 1, statement
    return change


def _node(id: str, **attrs: Any) -> Callable[[Record], None]:
    def change(record: Record) -> None:
        with record.write() as w:
            w.set(w.find(id), attrs=attrs)
    return change


def _hide(record: Record) -> None:
    with record.write() as w:
        w.set(w.find("a4"), hidden=False)


def _summary(record: Record) -> None:
    summary = next(row for row in record.structure() if row.kind == "summary" and row.id)
    node = record.node(summary.id)
    assert node is not None
    with record.write() as w:
        w.set(node.n, attrs={"last": node.attrs["last"] - 1})


def _head(record: Record) -> None:
    key = record.item("field", "branch")
    with record.write() as w:
        w.put("branch", key, {**record.item("branch", key), "head": w.find("a1")})


def _item(space: str, change: Callable[[Any], Any]) -> Callable[[Record], None]:
    def apply(record: Record) -> None:
        key, value = next(iter(record.items(space).items()))
        with record.write() as w:
            w.put(space, key, change(value))
    return apply


CHANGES: dict[str, tuple[str, Callable[[Record], None]]] = {
    "a text": ("everything", _sql("UPDATE part SET text='I look at it!' WHERE text='I look at it.'")),
    "the text of a question": ("helpers", _sql("UPDATE part SET text='Let somebody else look?' WHERE text='Let somebody else look'")),
    "the result of a call": ("rewound", _sql("UPDATE body SET data='5' WHERE id=(SELECT n*16+1 FROM node WHERE id='a4.1')")),
    "a missing part": ("everything", _sql("DELETE FROM part WHERE text='Two files.'")),
    "the order of parts": ("everything", _sql("UPDATE part SET idx=idx+100 WHERE text='I look at it.'")),
    "an edge": ("rewound", _sql("UPDATE node SET predecessor=(SELECT n FROM node WHERE id='a1') WHERE id='u3b'")),
    "a caller": ("helpers", _sql("UPDATE node SET caller=NULL WHERE id='h1'")),
    "the head": ("rewound", _head),
    "a hidden mark that is gone": ("rewound", _hide),
    "a hidden mark that is new": ("everything", _sql("UPDATE node SET hidden=1 WHERE id='a3'")),
    "the range of a summary": ("summarized", _summary),
    "an attribute": ("everything", _node("a1", provider="another")),
    "an attribute that is new": ("everything", _node("a1", note="new")),
    "a state": ("at-work", _sql("UPDATE node SET status='done' WHERE id='a3'")),
    "a time": ("copied", _sql("UPDATE node SET created=created+1 WHERE id='k1'")),
    "a name": ("everything", _sql("UPDATE node SET name='sh' WHERE id='a1.2'")),
    "the signature of reasoning": ("everything", _sql("UPDATE part SET attrs=NULL WHERE type='thinking' AND node=(SELECT n FROM node WHERE id='a1') AND idx=0")),
    "a picture": ("everything", _sql("DELETE FROM file WHERE name LIKE '%.png'")),
    "a field": ("copied", lambda record: _put(record, "field", "title", "Another title")),
    "a run row": ("at-work", _item("run.executions", lambda row: {**row, "status": "failed"})),
    "a document": ("everything", _item("document", lambda _value: "changed")),
    "what a branch is called": ("everything", _item("branch", lambda branch: {**branch, "name": "Another name"})),
}


def _put(record: Record, space: str, key: str, value: Any) -> None:
    with record.write() as w:
        w.put(space, key, value)


@pytest.mark.parametrize("what", CHANGES)
def test_a_change_is_found(state: Path, what: str) -> None:
    id, change = CHANGES[what]
    view, record = converted(state, id)
    change(record)
    assert comparison.differences(view, record), what
