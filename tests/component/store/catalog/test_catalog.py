"""The list of conversations: what a row says, which state of a record it keeps, and what a comparison corrects."""
from __future__ import annotations

import json
import os
import shutil
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from openprogram.state.store.catalog import Catalog
from openprogram.state.store.catalog import catalog as catalog_module
from openprogram.state.store.record import NotSaved, Record, copy, open_record, put_in_place, remove, restore
from openprogram.state.store.record import database as database_module
from openprogram.state.store.record.removal import delete
from tests.support.conversation_catalog import beside, conversation, everything, fields, rows
from tests.support.conversation_record import call, reply, result, user


def _titles(catalog: Catalog, **asked: Any) -> list[str | None]:
    return [row.title for row in catalog.conversations(**asked)]


# -- what a row says -----------------------------------------------------------


def test_a_row_says_what_a_list_shows(root: Path, catalog: Catalog) -> None:
    record = conversation(root, "Chat 1", "Fix   the\nbuild", title="Build", project="p", agent_id="main", pinned=True,
                          group="work", channel="telegram", x_unknown=1)
    node = reply(record, "a")
    number = call(record, node, "c", {"command": "ls"})
    with record.write() as w:
        w.put("source", "claude-code:abc", {"file": "f"})
        w.put("run.executions", "e1", {"state": "running"})
    assert catalog.update(record)
    row = catalog.conversation("Chat 1")
    assert row is not None
    assert (row.title, row.preview, row.project, row.agent, row.status, row.messages) == (
        "Build", "Fix the build", "p", "main", "running", 2)
    assert row.pinned and not row.archived and not row.unread
    assert row.more == {"channel": "telegram", "group": "work", "origin": "claude-code",
                        "last": {"role": "user", "text": "Fix the build"}}
    assert row.created == 1000 and row.updated == record.node("c").created and row.size > 0
    assert catalog.conversation_of("e1") == "Chat 1"
    source = catalog.source("claude-code:abc")
    assert source is not None and (source.conversation, source.fate) == ("Chat 1", "followed")

    result(record, number, "x")
    with record.write() as w:
        w.set(node, status="done")
        w.put("source", "claude-code:abc", None)
    assert catalog.update(record) and not catalog.update(record)
    row = catalog.conversation("Chat 1")
    assert row is not None and row.status == "idle"
    assert catalog.source("claude-code:abc") is None and catalog.conversation_of("e1") == "Chat 1"


def test_a_conversation_without_a_beginning_is_listed_by_its_first_message(root: Path, catalog: Catalog) -> None:
    """A schedule and an old command line wrote messages and never a time of their own; the list left them out."""
    record = conversation(root, "Chat 1", "Fix the build", created=None)
    reply(record, "a")
    catalog.update(record)
    empty = open_record("Chat 2", create=True, root=root)
    fields(empty, title="Nothing yet")
    catalog.update(empty)
    (row,) = catalog.conversations()
    assert (row.id, row.created) == ("Chat 1", record.node("u1").created)


def test_the_preview_is_what_a_person_asked_last_on_the_branch_in_use(root: Path, catalog: Catalog) -> None:
    record = conversation(root, "c", "first")
    with record.write() as w:
        w.advance("other", w.head("main"))
        hidden = w.node("n", "user", predecessor=w.head("main"), attrs={"display": "runtime"})
        w.part(hidden, "text", "a note of the runtime")
        w.advance("main", hidden)
    user(record, "o", "on the other branch", branch="other")
    catalog.update(record)
    assert catalog.conversation("c").preview == "first"
    fields(record, branch="other")
    catalog.update(record)
    assert catalog.conversation("c").preview == "on the other branch"
    with record.write() as w:
        w.set(w.find("o"), hidden=True)
    catalog.update(record)
    assert catalog.conversation("c").preview == "first"


def test_a_row_says_who_spoke_last_and_how_it_begins(root: Path, catalog: Catalog) -> None:
    record = conversation(root, "c", "What did it cost?")
    node = reply(record, "a")
    with record.write() as w:
        w.part(node, "text", "## Cost\n\nIt was **3 dollars**, see [the list](x).")
    catalog.update(record)
    asked = {"role": "user", "text": "What did it cost?"}
    row = catalog.conversation("c")
    assert row is not None and row.more["last"] == asked        # what is still written is no last word
    with record.write() as w:
        w.set(node, status="done")
    assert catalog.update(record)
    row = catalog.conversation("c")
    assert row is not None and row.preview == "What did it cost?"
    assert row.more["last"] == {"role": "assistant", "text": "Cost It was 3 dollars, see the list."}
    reply(record, "silent", status="done")
    user(record, "n", "And now?")
    catalog.update(record)
    row = catalog.conversation("c")
    assert row is not None and row.more["last"] == {"role": "user", "text": "And now?"}


def test_a_message_with_long_attributes_is_judged_like_any_other(root: Path, catalog: Catalog) -> None:
    """Long ones are packed, so no SQL function can look into them."""
    record = conversation(root, "c", "a person asked")
    with record.write() as w:
        node = w.node("goal", "user", predecessor=w.head("main"),
                      attrs={"display": "runtime", "note": "".join(chr(65 + i * 7 % 57) for i in range(4000))})
        w.part(node, "text", "the goal goes on")
        w.advance("main", node)
    catalog.update(record)
    row = catalog.conversation("c")
    assert row is not None and row.preview == "a person asked"


def test_what_was_brought_from_another_agent_names_it(root: Path, catalog: Catalog) -> None:
    catalog.update(conversation(root, "c", imported_from={"agent": "codex"}))
    row = catalog.conversation("c")
    assert row is not None and row.more["origin"] == "codex"


def test_a_row_carries_cross_list_metadata(root: Path, catalog: Catalog) -> None:
    native = conversation(
        root, "native", "hello",
        title="Native chat",
        provider_override="openai",
        model_override="gpt-5",
        work_dir="/tmp/work-native",
    )
    head = native.node("u1").n
    with native.write() as w:
        w.put("branch", "b-live", {"head": head, "name": "Fix parser"})
        w.put("branch", "b-aborted", {"head": head, "name": "Abandoned", "status": "aborted"})
    catalog.update(native)

    imported = conversation(
        root, "imported", "hi",
        title="Imported chat",
        harness="codex",
        provider_override="codex-harness",
        model_override="gpt-5.4",
        imported_from={"agent": "codex", "cwd": "/tmp/codex-project"},
    )
    with imported.write() as w:
        w.put("source", "codex:sess-1", {"turns": 1})
    catalog.update(imported)

    native_row = catalog.conversation("native")
    assert native_row is not None
    assert native_row.more["provider_override"] == "openai"
    assert native_row.more["model_override"] == "gpt-5"
    assert native_row.more["work_dir"] == "/tmp/work-native"
    assert native_row.more["branch_names"] == ["Fix parser"]

    imported_row = catalog.conversation("imported")
    assert imported_row is not None
    assert imported_row.more["origin"] == "codex"
    assert imported_row.more["harness"] == "codex"
    assert imported_row.more["provider_override"] == "codex-harness"
    assert imported_row.more["imported_cwd"] == "/tmp/codex-project"
    assert "branch_names" not in imported_row.more

    private_conv = conversation(root, "priv", "secret", title="Private", private=True)
    with private_conv.write() as w:
        w.put("branch", "b-priv", {"head": private_conv.node("u1").n, "name": "Secret branch"})
    catalog.update(private_conv)
    priv_row = catalog.conversation("priv")
    assert priv_row is not None and "branch_names" not in priv_row.more

    assert catalog.older_rows() == []
    with catalog.write() as w:
        w.sql("UPDATE conversation SET rule=? WHERE id='native'", (catalog_module.RULE - 1,))
        w.sql("UPDATE conversation SET rule=0 WHERE id='imported'")
    assert catalog.older_rows() == ["native"]


def test_messages_with_large_attributes_have_a_preview_too(root: Path, catalog: Catalog) -> None:
    record = conversation(root, "c")
    large = {"memory": "It likes lists. " * 100}    # compressed in the record
    with record.write() as w:
        for text, attrs in (("What did it cost?", large), ("a note of the runtime", {**large, "display": "runtime"})):
            node = w.node(text, "user", predecessor=w.head("main"), attrs=attrs)
            w.part(node, "text", text)
            w.advance("main", node)
    catalog.update(record)
    found = catalog.conversation("c")
    assert found is not None and found.preview == "What did it cost?"


def test_the_list_is_ordered_and_filtered(root: Path, catalog: Catalog) -> None:
    for i in range(6):
        catalog.update(conversation(root, f"c{i}", title=f"t{i}", updated=100 + i, archived=i == 2, project=f"p{i % 2}",
                                    agent_id="a" if i < 3 else "b", source="cron" if i == 5 else None))
    fields(open_record("draft", create=True, root=root), title="draft")     # chosen settings, and no message yet
    catalog.update(open_record("draft", root=root))
    assert _titles(catalog) == ["t5", "t4", "t3", "t1", "t0"]
    assert _titles(catalog, limit=2, offset=1) == ["t4", "t3"]
    assert _titles(catalog, archived=True) == ["t2"] and _titles(catalog, archived=None, limit=None)[3] == "t2"
    assert _titles(catalog, project="p0") == ["t4", "t0"]
    assert _titles(catalog, agent="b", source="cron") == ["t5"]
    assert (catalog.count(), catalog.count(archived=None), catalog.count(project="p0")) == (5, 6, 2)
    draft = catalog.conversation("draft")
    assert draft is not None and draft.created is None
    fields(open_record("draft", root=root), created=1)
    catalog.update(open_record("draft", root=root))
    assert "draft" in _titles(catalog)


def test_who_follows_the_list_gets_each_change_once(root: Path, catalog: Catalog) -> None:
    one, two = (conversation(root, id, title=id) for id in ("one", "two"))
    catalog.update(one)
    catalog.update(two)
    first = catalog.changes(0)
    assert {row.id for row in first.rows} == {"one", "two"} and first.gone == []
    assert catalog.changes(first.stamp) == ([], [], first.stamp)
    fields(one, title="new")
    catalog.update(one)
    remove(two)
    catalog.update(two)
    second = catalog.changes(first.stamp)
    assert [row.title for row in second.rows] == ["new"] and second.gone == ["two"]
    assert second.stamp > first.stamp
    # What no list shows is no change of the list: a draft of an answer has a new stamp and nothing else.
    with one.write() as w:
        w.put("x.test", "k", "v")
    assert catalog.update(one) is False
    assert catalog.changes(second.stamp).rows == [] and catalog.stamps()["one"] == one.changes(0).stamp


# -- which state it keeps ------------------------------------------------------


def test_who_begins_to_follow_the_list_starts_after_its_last_change(root: Path, catalog: Catalog) -> None:
    assert catalog.latest() == 0
    catalog.update(conversation(root, "a"))
    stamp = catalog.latest()
    assert catalog.changes(stamp).rows == []
    catalog.update(conversation(root, "b"))
    assert [row.id for row in catalog.changes(stamp).rows] == ["b"] and catalog.latest() > stamp


def test_a_stamp_at_rest_is_that_of_the_record(root: Path, catalog: Catalog) -> None:
    """One a process has open may be ahead of its row."""
    catalog.attach()
    for id in ("a", "b"):
        catalog.update(conversation(root, id))
    record = open_record("a", root=root)
    fields(record, title="now")
    assert set(catalog.stamps()) == {"a", "b"} and set(catalog.stamps(at_rest=True)) == {"b"}
    record.rest()
    assert set(catalog.stamps(at_rest=True)) == {"a", "b"}


def test_an_older_state_never_replaces_a_newer_one(root: Path, catalog: Catalog) -> None:
    record = conversation(root, "c", title="old")
    catalog.update(record)
    fields(record, title="newer")
    late = record.visit(lambda db: catalog._facts(record, db))      # a process that is slow between its two steps
    fields(record, title="newest")
    assert catalog.update(record)
    assert catalog.note(lambda w: catalog._write_facts(w, late)) is False
    assert _titles(catalog) == ["newest"]
    # Nor does it bring back one that was removed since.
    late = record.visit(lambda db: catalog._facts(record, db))
    remove(record)
    catalog.update(record)
    assert catalog.note(lambda w: catalog._write_facts(w, late)) is False
    assert _titles(catalog) == []
    restore(record)
    assert catalog.update(record) and _titles(catalog) == ["newest"]


def test_one_that_is_deleted_while_its_row_is_made_does_not_come_back(
        root: Path, catalog: Catalog, monkeypatch: pytest.MonkeyPatch) -> None:
    from openprogram.state.store.catalog import delete as delete_everywhere
    record = conversation(root, "c", title="secret")
    catalog.update(record)
    slow = Record(record.folder)            # of another process, between its two steps
    real = slow.flush

    def meanwhile(*arguments: Any, **options: Any) -> None:
        real(*arguments, **options)
        slow.close()
        assert delete_everywhere(record)
    fields(slow, title="newer secret")
    monkeypatch.setattr(slow, "flush", meanwhile)
    assert catalog.update(slow) is False
    assert catalog.conversation("c") is None and catalog.stamps() == {} and catalog.changes(0).rows == []
    assert catalog.clean() and b"secret" not in everything(root)


def test_a_row_is_written_after_its_record_has_reached_the_disk(
        root: Path, catalog: Catalog, monkeypatch: pytest.MonkeyPatch) -> None:
    record = conversation(root, "c", title="old")
    catalog.update(record)
    other = Record(record.folder)           # what another process wrote counts too
    fields(other, title="new")

    def refused(_descriptor: int) -> None:
        raise OSError("refused")
    monkeypatch.setattr(database_module, "flush_file", refused)
    with pytest.raises(NotSaved):
        catalog.update(record)
    monkeypatch.undo()
    assert _titles(catalog) == ["old"]
    catalog.update(record)
    assert _titles(catalog) == ["new"]
    other.close()


def test_a_comparison_takes_the_state_of_a_record_that_lost_its_end(root: Path, catalog: Catalog) -> None:
    record = conversation(root, "c", title="kept")
    fields(record, title="first")
    kept = Path(record._journal).read_bytes()
    with record.write() as w:
        w.put("field", "title", "lost")
        w.put("run.executions", "lost", {})
        w.put("source", "codex:lost", {})
    catalog.update(record)
    record.close()
    # A power failure takes the end of the journal, and the catalog had reached the disk.
    Path(record._journal).write_bytes(kept)
    os.unlink(record.path + "-shm")
    assert catalog.update(record) is False and _titles(catalog) == ["lost"]
    compared = catalog.compare()
    assert compared.changed == ["c"] and _titles(catalog) == ["first"]
    assert catalog.conversation_of("lost") is None and catalog.source("codex:lost") is None
    assert catalog.compare().changed == []
    assert catalog.stamps()["c"] == record.changes(0).stamp


def test_a_comparison_takes_the_state_of_a_restored_backup(root: Path, catalog: Catalog, tmp_path: Path) -> None:
    record = conversation(root, "c", title="in the backup")
    copy(record, tmp_path / "backup.sqlite")
    fields(record, title="later")
    catalog.update(record)
    put_in_place(tmp_path / "backup.sqlite", record.path)
    assert catalog.update(record) is False and _titles(catalog) == ["later"]
    assert catalog.compare(["other"]).looked == 0
    assert catalog.compare(["c"]).changed == ["c"] and _titles(catalog) == ["in the backup"]


def test_a_comparison_corrects_everything_that_differs(root: Path, catalog: Catalog) -> None:
    for id in ("same", "wrong", "missing", "gone", "Upper/case"):
        catalog.update(conversation(root, id, title=id))
    with catalog.write() as w:
        w.sql("UPDATE conversation SET title='?', pinned=1 WHERE id='wrong'")
        w.sql("UPDATE conversation SET rule=0 WHERE id='same'")
        w.sql("DELETE FROM conversation WHERE id='missing'")
        w.sql("INSERT INTO execution(id, conversation) VALUES('e', 'wrong')")
    shutil.rmtree(open_record("gone", root=root).folder)
    assert catalog.compared is None
    compared = catalog.compare()
    assert compared.looked == 4 and sorted(compared.changed) == ["missing", "wrong"] and compared.gone == ["gone"]
    assert sorted(title or "" for title in _titles(catalog)) == ["Upper/case", "missing", "same", "wrong"]
    assert catalog.conversation_of("e") is None and catalog.compared is not None
    assert catalog.changes(0).gone == ["gone"]
    assert catalog.compare() == (4, [], [], {})
    assert beside(root) == {"record.lock", "record.sqlite"}


def test_a_comparison_names_what_it_cannot_read_and_goes_on(root: Path, catalog: Catalog) -> None:
    for id in "abc":
        catalog.update(conversation(root, id, title=id))
    Path(open_record("b", root=root).path).write_bytes(b"no database" * 1000)
    (root / "empty").mkdir()
    compared = catalog.compare()
    assert compared.unreadable == {"b": "Damaged"} and compared.looked == 3
    assert len(_titles(catalog)) == 3       # the row of the damaged one stays


def test_a_writer_waits_while_its_record_is_compared(
        root: Path, catalog: Catalog, monkeypatch: pytest.MonkeyPatch) -> None:
    record = conversation(root, "c", title="before")
    other = Record(record.folder)
    fields(other, title="now")      # in use elsewhere
    seen = []
    real = catalog._write_facts

    def slow(*arguments: Any, **options: Any) -> bool:
        writer = threading.Thread(target=lambda: (fields(other, title="after"), seen.append("written")))
        writer.start()
        writer.join(0.2)
        seen.append("noted")
        waiting.append(writer)
        return real(*arguments, **options)
    waiting: list[threading.Thread] = []
    monkeypatch.setattr(catalog, "_write_facts", slow)
    catalog.compare()
    waiting[0].join()
    assert seen == ["noted", "written"] and _titles(catalog) == ["now"]
    other.rest()


# -- the file itself -----------------------------------------------------------


def _many(root: Path, catalog: Catalog) -> None:
    (root.parent / "projects" / "p1").mkdir(parents=True)
    (root.parent / "projects" / "p1" / "project.json").write_text(json.dumps({"name": "One"}), encoding="utf-8")
    catalog.note_project("p1", {"name": "One"})
    catalog.attach()
    for i in range(8):
        record = conversation(root, f"c{i}", f"message {i}", title=f"t{i}")
        with record.write() as w:
            w.put("source", f"codex:{i}", {})
            w.put("run.executions", f"e{i}", {})
        node = reply(record, "a")
        result(record, call(record, node, "k", {"command": "ls"}), "out")
        if i != 3:
            with record.write() as w:
                w.set(node, status="done")
        record.rest()
    remove(open_record("c1", root=root))
    delete(open_record("c2", root=root))
    catalog.forget("c2", ["codex:2"])
    open_record("c1", root=root).rest()


def test_a_rebuild_equals_what_was_kept(root: Path, catalog: Catalog) -> None:
    _many(root, catalog)
    kept = rows(catalog)
    assert len(kept["conversation"]) == 6 and ("codex:2", "c2", "deleted") in kept["source"] and kept["open"] == []
    catalog.rest()
    for name in os.listdir(root.parent):
        if name.startswith("catalog."):
            os.unlink(root.parent / name)
    assert catalog.conversations() == [] and catalog.compared is None
    assert len(catalog.compare().changed) == 6
    assert rows(catalog) == kept


@pytest.mark.skipif(os.name == "nt", reason="Windows deletes no file that is open")
@pytest.mark.parametrize("journal_too", [True, False])
def test_the_file_may_be_deleted_while_it_is_open(root: Path, catalog: Catalog, journal_too: bool) -> None:
    catalog.update(conversation(root, "c", title="t"))
    assert os.path.exists(catalog._journal)
    os.unlink(catalog.path)
    if journal_too:
        os.unlink(catalog._journal)
    assert catalog.conversations() == []
    catalog.update(open_record("c", root=root))
    assert _titles(catalog) == ["t"]


def test_a_damaged_file_is_made_again_once(root: Path, catalog: Catalog) -> None:
    catalog.update(conversation(root, "c", title="t"))
    catalog.rest()
    size = os.path.getsize(catalog.path)
    with open(catalog.path, "r+b") as file:
        file.seek(catalog.PAGE)
        file.write(os.urandom(size - catalog.PAGE))
    before = os.stat(catalog.path).st_ino
    with open(catalog.path, "rb"):
        others = [Catalog(root), Catalog(root)]
        assert [other.conversations() for other in others] == [[], []]
    inode = os.stat(catalog.path).st_ino
    # Windows deletes no file that is open: it is emptied where it is.
    assert (inode == before) == (os.name == "nt")
    catalog.compare()
    assert _titles(others[0]) == _titles(others[1]) == ["t"] and os.stat(catalog.path).st_ino == inode
    for other in others:
        other.close()
    catalog.rest()
    Path(catalog.path).write_bytes(b"no database at all" * 200)
    fresh = Catalog(root)       # the constructor finds the damage
    assert fresh.compare().changed == ["c"]
    fresh.close()


def test_one_catalog_is_one_object(root: Path, catalog: Catalog) -> None:
    assert Catalog.at(root) is catalog and Catalog.at(str(root) + "/") is catalog


# -- who has it open -----------------------------------------------------------


def _open(catalog: Catalog) -> list[tuple[str, str]]:
    return rows(catalog)["open"]


def test_a_conversation_is_in_open_from_before_its_first_write_until_it_rests(
        root: Path, catalog: Catalog, monkeypatch: pytest.MonkeyPatch) -> None:
    catalog.attach()
    record = open_record("c", create=True, root=root)
    record.screen()
    assert _open(catalog) == []
    durable = []
    real = catalog.write
    monkeypatch.setattr(catalog, "write", lambda flushed=True, **wait: durable.append(flushed) or real(flushed, **wait))
    with record.write() as w:
        # Seen by everybody else, and on the disk, before anything of this write is.
        assert _open(catalog) == [("c", catalog_module.this_process())] and durable == [True]
        w.put("field", "created", 1)
    assert catalog.left_open() == [] and catalog.left_open(lambda _process: False) == ["c"]
    node = reply(record, "a")
    assert catalog.conversation("c") is None        # its row is made when it is told to, or at rest
    record.rest()
    assert _open(catalog) == []
    assert catalog.conversation("c").status == "running"
    # Something in it is not over and nobody has it open: its writer died after the last rest.
    assert catalog.left_open() == ["c"]
    with record.write() as w:
        w.set(node, status="interrupted")
    assert catalog.left_open() == []
    record.rest()
    assert catalog.left_open() == [] and catalog.conversation("c").status == "idle"


def test_what_a_dead_process_left_is_named_until_it_is_settled(root: Path, catalog: Catalog) -> None:
    dead, alive = "1 none", catalog_module.this_process()
    for id in "abc":
        conversation(root, id)
    with catalog.write() as w:
        for id, process in (("a", dead), ("b", alive), ("c", dead), ("c", alive)):
            w.sql("INSERT INTO open(conversation, process, since) VALUES(?,?,1)", (id, process))
    assert catalog.left_open() == ["a"]     # `c` is written by one that lives; it sees what the dead one left
    assert catalog.left_open(in_use=True) == ["a", "c"]     # which is not enough for its row
    catalog.settled(open_record("a", root=root))
    catalog.settled(open_record("c", root=root))
    assert _open(catalog) == [("b", alive), ("c", alive)] and catalog.left_open() == []
    assert catalog.conversation("a") is not None


def test_a_catalog_that_cannot_be_written_stops_no_conversation(
        root: Path, catalog: Catalog, monkeypatch: pytest.MonkeyPatch) -> None:
    catalog.attach()
    record = open_record("c", create=True, root=root)

    def full(*_arguments: Any, **_options: Any) -> Any:
        raise sqlite3.OperationalError("database or disk is full")
    monkeypatch.setattr(catalog, "write", full)
    user(record, "a", "x")
    assert record.rest() is True
    monkeypatch.undo()
    user(record, "b", "x")
    assert _open(catalog) == [("c", catalog_module.this_process())]
    record.rest()
    assert _open(catalog) == [] and catalog.conversation("c").messages == 2


def test_a_process_that_was_stopped_in_the_catalog_holds_no_conversation_up(
        root: Path, catalog: Catalog, monkeypatch: pytest.MonkeyPatch) -> None:
    """It keeps the lock for as long as it is stopped. One write waits a moment, those after it do not."""
    monkeypatch.setattr(catalog_module, "_PATIENCE", 0.2)
    catalog.attach()
    record = open_record("c", create=True, root=root)
    stopped = Catalog(root)
    with stopped.write():
        began = time.monotonic()
        user(record, "a", "x")
        assert 0.2 <= time.monotonic() - began < 5
        monkeypatch.setattr(catalog, "note", lambda *_arguments, **_options: pytest.fail("asked again at once"))
        user(record, "b", "x")
        monkeypatch.undo()
        monkeypatch.setattr(catalog_module, "_PATIENCE", 0.2)
        monkeypatch.setattr(catalog, "_busy_until", 0.0)
        assert record.rest() is True
    user(record, "c", "x")
    assert _open(catalog) == [("c", catalog_module.this_process())]
    # A conversation that was closed without the catalog being told is closed once more.
    with stopped.write():
        database_module._upkeep._do(record, False)
    assert _open(catalog) != [] and record in database_module._upkeep._uses
    database_module._upkeep._do(record, False)
    assert _open(catalog) == [] and catalog.conversation("c").messages == 3
    stopped.close()


# -- sources and projects ------------------------------------------------------


def test_what_became_of_the_conversations_of_other_agents(root: Path, catalog: Catalog) -> None:
    catalog.leave_out("codex:empty", {"size": 1})
    catalog.leave_out("codex:empty", {"size": 2})
    catalog.leave_out("codexer:x", {})
    record = conversation(root, "c")
    with record.write() as w:
        w.put("source", "codex:a", {"turns": 1})
    catalog.update(record)
    catalog.leave_out("codex:a", {})        # it is followed, so nothing changes
    assert {key: (source.fate, source.facts) for key, source in catalog.sources("codex").items()} == {
        "codex:a": ("followed", {"turns": 1}), "codex:empty": ("left_out", {"size": 2})}
    with record.write() as w:
        w.put("source", "codex:empty", {})      # it was brought in after all
    catalog.update(record)
    assert catalog.source("codex:empty").fate == "followed"
    delete(record)
    catalog.compare()       # the mark of the deletion says what it followed
    assert {source.fate for source in catalog.sources("codex").values()} == {"deleted"}
    assert catalog.source("codex:a").conversation == "c" and catalog.source("codex:none") is None


def test_a_session_that_only_runs_in_a_conversation_stays_with_the_one_it_came_in_as(root: Path, catalog: Catalog) -> None:
    brought, native = conversation(root, "brought"), conversation(root, "native")
    for record, how_far in ((brought, {"turns": 2}), (native, {"engine": True})):
        with record.write() as w:
            w.put("source", "codex:both", how_far)
        catalog.update(record)
    with native.write() as w:
        w.put("source", "hermes:own", {"engine": True})
    catalog.update(native)
    assert (catalog.source("codex:both").conversation, catalog.source("hermes:own").conversation) == ("brought", "native")
    assert catalog.conversations_from("BOTH") == ["brought"]
    assert [catalog.conversation(id).more.get("origin") for id in ("brought", "native")] == ["codex", None]


def test_the_projects_come_from_their_files(root: Path, catalog: Catalog) -> None:
    folder = root.parent / "projects" / "p1"
    folder.mkdir(parents=True)
    (folder / "project.json").write_text(json.dumps({"name": "One"}), encoding="utf-8")
    catalog.note_project("old", {"name": "Old"})
    catalog.compare()
    assert catalog.projects() == {"p1": {"name": "One"}}
    catalog.note_project("p1", {"name": "Uno"})
    assert catalog.projects() == {"p1": {"name": "Uno"}}
    catalog.note_project("p1", None)
    assert catalog.projects() == {}
