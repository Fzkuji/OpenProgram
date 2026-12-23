"""What the record of a converted conversation holds, said without the comparison the converter makes itself."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from openprogram.operations.convert_records import convert_some
from openprogram.state.store.catalog import open_catalog
from openprogram.state.store.record import Record, open_record
from tests.support.old_conversations import READ
from tests.support.run_rows import read_run_rows

KEPT: dict[str, Any] = json.loads(READ.read_text(encoding="utf-8"))


@pytest.fixture
def records(state: Path) -> dict[str, Record]:
    step = convert_some(state)
    assert {result.id: result.state for result in step.results} == dict.fromkeys(KEPT, "converted") and not step.more
    return {id: open_record(id, root=state / "conversations") for id in KEPT}


def _ids(record: Record, at: str, **how: Any) -> list[str]:
    return [node.id for node in record.chain(at, **how)]


def test_every_branch_has_its_messages_and_the_conversation_is_on_the_same_one(records: dict[str, Record]) -> None:
    for id, record in records.items():
        kept = KEPT[id]
        found = {tuple(_ids(record, key, to_summary=False)) for key in record.items("branch")}
        shown = {tuple(chain) for chain in kept["branches"].values()} | {tuple(kept["active"])}
        assert shown <= found, id
        # The old form also kept a name for what a list no longer shows: merged, or gone on under another name.
        merged = record.item("field", "merged_heads") or []
        assert all(chain[-1] in merged or any(chain == other[:len(chain)] for other in shown) for chain in found - shown), id
        assert _ids(record, record.item("field", "branch"), to_summary=False) == kept["active"], id


def test_a_reply_has_its_rounds_calls_and_reasoning(records: dict[str, Record]) -> None:
    parts = records["everything"].parts("a1", bodies=True)
    assert [part.type for part in parts] == [
        "thinking", "text", "call", "round", "thinking", "call", "call", "round", "text", "round"]     # each ends with its round
    assert parts[1].text == "I look at it." and parts[0].attrs["signature"] == "sig-1"
    ls, read, search = (part.node for part in parts if part.type == "call")
    assert ls is not None and (ls.name, ls.input, ls.output, ls.status) == ("bash", {"command": "ls"}, "a.txt\nb.txt", "done")
    assert read is not None and read.status == "failed" and read.output == "[error] no such file"
    assert search is not None and search.output == "found"      # it stood only in the reply


def test_what_was_withdrawn_is_hidden_and_not_lost(records: dict[str, Record]) -> None:
    rewound = records["rewound"]
    hidden = {row.id for row in rewound.structure() if row.hidden is not None}
    assert {"u3", "a3", "u4", "a4"} <= hidden and not {"u1", "a1", "u2", "a2", "u3b", "a3b"} & hidden
    text, call, _round = rewound.parts("a4")
    assert text.text == "Answer 4" and call.node is not None and call.node.id == "a4.1"


def test_a_summary_replaces_the_messages_it_covers_in_a_request_only(records: dict[str, Record]) -> None:
    record = records["summarized"]
    sent = [message.node.id for message in record.request(record.item("field", "branch"))]
    covering = record.node(sent[0])
    assert covering is not None and covering.kind == "summary" and sent[1:] == ["u7", "a7"]
    assert [message.node.id for message in record.request(next(
        key for key, branch in record.items("branch").items() if _ids(record, key)[-1] == "a3b"))][-2:] == ["u3b", "a3b"]


def test_turns_that_were_at_work_or_waited_for_a_person_are_interrupted(records: dict[str, Record]) -> None:
    record = records["at-work"]
    states = {id: node.status for id in ("a1", "a2", "a2.1", "a3", "a3.1") if (node := record.node(id))}
    assert states == {"a1": "done", "a2": "interrupted", "a2.1": "interrupted", "a3": "interrupted", "a3.1": "interrupted"}
    assert {key: row["status"] for key, row in record.items("run.executions").items()} == {
        "e1": "completed", "e2": "interrupted", "e3": "interrupted"}
    assert [part.type for part in record.parts("a1")] == ["call", "round", "steer", "call", "round", "text", "round"]


def test_files_documents_functions_and_helpers_come_along(state: Path, records: dict[str, Record]) -> None:
    record = records["everything"]
    picture = next(part for part in record.parts("u2") if part.type == "file")
    assert picture.file is not None and record.files.read(picture.file.stored).startswith(b"\x89PNG")
    assert "".join(part.text or "" for part in record.parts("long", bodies=True)) == "word " * 14_000
    assert record.items("document")["note.txt"] == "not JSON"
    assert (state / "conversations/everything/work/attachments/n.txt").read_text() == "attached"
    helpers = records["helpers"]
    call = helpers.node("a1.0")
    first = helpers.node("h1")
    assert call is not None and first is not None and first.caller == call.n
    assert any(space.startswith("step.") for space, in helpers.read(lambda db: db.execute(
        "SELECT DISTINCT space FROM item").fetchall()))


def test_a_copy_and_its_origin_name_each_other(records: dict[str, Record]) -> None:
    assert records["copied"].item("field", "forked_from") == {"conversation": "helpers", "node": "a1"}
    assert records["helpers"].item("fork", "copied")["node"] == "a1"


def test_the_list_of_conversations_is_complete_and_equals_what_a_comparison_makes(
        state: Path, records: dict[str, Record]) -> None:
    for record in records.values():
        record.rest()
    catalog = open_catalog(state / "conversations")
    assert {row.id: row.title for row in catalog.conversations(archived=None)} == {id: f"About {id}" for id in KEPT}
    assert catalog.conversation_of("e2") == "at-work"
    assert catalog.compare().changed == []


def test_the_store_in_use_reads_the_kept_conversations_as_the_program_that_wrote_them(state: Path) -> None:
    from openprogram.state.store.session.session_store import SessionStore

    convert_some(state)
    store = SessionStore(state / "projects")
    for id, kept in KEPT.items():
        assert [message["id"] for message in store.get_branch(id)] == kept["active"], id
        assert {branch["head_msg_id"] for branch in store.list_branches(id)} == set(kept["branches"]), id
        assert store.get_session(id)["title"] == f"About {id}"
    assert store.state_file("everything", "note.txt").read_text() == "not JSON"
    assert json.loads(store.state_file("everything", "todos.json").read_text())["version"] == 1
    runs = {row["execution_id"] for row in read_run_rows(store, "at-work", "executions")}
    assert {"e1", "e2", "e3"} <= runs
