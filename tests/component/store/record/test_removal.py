"""Purging messages and deleting conversations: what must be gone is looked for in the raw files."""
from __future__ import annotations

import json
import os
import random
import sqlite3
import time
from pathlib import Path
from typing import Any

import pytest

from openprogram.state.store.record import (
    OUTPUT, PRINTED, Deleted, NeedsNewer, Purged, Record, clean, copies_of, copy, delete, export, finish_deletions, fork,
    import_record, is_deleted, open_record, purge, put_in_place, remove, repair, restore, sweep_files)
from openprogram.state.store.record import removal
from tests.support.conversation_record import call, content, raw, reply, result, summary, texts, user


def _turns(record: Record, turns: int) -> None:
    for i in range(turns):
        user(record, f"u{i}", f"typed-{i:03d}-" * 5)
        node = reply(record, f"a{i}")
        result(record, call(record, node, f"c{i}", {"command": f"secret-{i:03d}-" * 100}), f"hidden-{i:03d}-" * 400)
        with record.write(False) as w:
            w.part(node, "text", f"answer-{i:03d}")
            w.set(node, status="done")


def test_a_purge_in_the_middle(record: Record) -> None:
    _turns(record, 30)
    before = record.structure()
    stamp = record.changes(0).stamp
    assert purge(record, ["u10", "a10", "u29"]) is True
    after = record.structure()
    assert [(row.n, row.id, row.predecessor, row.caller, row.depth) for row in after] == [
        (row.n, row.id, row.predecessor, row.caller, row.depth) for row in before]
    gone = [row for row in after if row.status == "purged"]
    assert [row.id for row in gone] == ["u10", "a10", "c10", "u29"]
    assert all(row.name is None and row.brief is None for row in gone)
    assert {node.id for node in record.changes(stamp).nodes} == {"u10", "a10", "c10", "u29"}
    said = texts(record)
    assert len(said) == 57 and said[0].startswith("typed-000") and said[-1] == "answer-029"
    record.rest()
    left = raw(record.folder)
    for word in (b"typed-010", b"hidden-010", b"answer-010", b"typed-029"):
        assert word not in left
    assert b"typed-011" in left
    content(record)


def _mixed_pages(record: Record, chance: random.Random) -> list[int]:
    """Parts written in no order, so that pages of the tree are split again and again."""
    order = list(range(400))
    with record.write(False) as w:
        numbers = [w.node(f"n{i}", "user") for i in order]
    for _ in range(6):
        chance.shuffle(order)
        with record.write(False) as w:
            for i in order:
                w.part(numbers[i], "text", f"<word-{i:03d}>" * chance.randint(1, 40), attrs={"a": f"<word-{i:03d}>"})
    return order


def _words(record: Record) -> set[int]:
    left = raw(record.folder)
    return {i for i in range(400) if f"<word-{i:03d}>".encode() in left}


def test_no_copy_of_a_purged_text_stays_in_a_page(record: Record, monkeypatch: pytest.MonkeyPatch) -> None:
    """A page that is split keeps the rows that moved away in its unused part, and ``secure_delete`` misses them."""
    monkeypatch.setattr(removal, "_SCRUB", 100)
    chance = random.Random(3)
    kept = _mixed_pages(record, chance)
    other = Record(record.folder)
    assert len(other.structure()) == 400        # it has pages in its memory that the purge overwrites on the disk
    for turn in range(8):
        gone = [kept.pop() for _ in range(25)]
        assert purge(record, [f"n{i}" for i in gone])
        assert _words(record) == set(kept)
        with other.write(False) as w:
            for i in kept[:50]:
                node = w.find(f"n{i}")
                assert node is not None
                w.part(node, "text", f"<word-{i:03d}>" * turn)
        assert _words(record) == set(kept)
    other.rest()
    record.rest()
    assert _words(record) == set(kept)
    content(record)


def test_without_overwriting_the_unused_parts_text_stays(record: Record, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(removal, "scrub", lambda *_values: None)
    kept = _mixed_pages(record, random.Random(3))
    gone = [kept.pop() for _ in range(200)]
    for i in gone:
        purge(record, [f"n{i}"])
    assert _words(record) > set(kept)


def test_a_corrected_text_is_gone_after_a_clean(record: Record) -> None:
    from openprogram.state.store.record import NewPart
    with record.write() as w:
        node = w.node("a", "user", attrs={"source": "agent"})
        w.part(node, "text", "the-secret")
    with record.write() as w:
        w.correct(node, parts={0: NewPart("text", "clean")})
    assert clean(record) is True
    assert b"the-secret" not in raw(record.folder)


def test_what_was_made_from_a_message_goes_with_it(record: Record) -> None:
    u = [user(record, f"u{i}", f"plain {i}") for i in range(6)]
    answer = reply(record, "a")
    number = call(record, answer, "c", {"command": "x"})
    other = call(record, answer, "d", {"command": "y"})
    summary(record, "s1", u[0], u[1], "SUMMARY-ONE")
    summary(record, "s2", u[0], u[4], "SUMMARY-TWO")
    with record.write() as w:
        w.view(answer, {number: ("cleared", "STUB-GONE"), other: ("cleared", "STUB-KEPT")})
        w.operation("k", "rewind", nodes=[u[3]], text="OPERATION")
        w.put("field", "title", "TITLE", node=u[3])
        w.put("run.input", "r", {"text": "RUN-INPUT"}, node=u[3])
        w.put("branch", "named", {"head": u[5], "name": "BRANCH-NAME", "name_from": u[3], "color": 1})
        steer = w.node("u9", "user")
        w.part(steer, "text", "STEER")
        w.part(answer, "steer", ref=steer)
    assert purge(record, ["u3", "c"])
    assert texts(record)[:2] == ["SUMMARY-ONE", "plain 2"]
    left = raw(record.folder)
    for word in (b"SUMMARY-TWO", b"STUB-GONE", b"OPERATION", b"TITLE", b"RUN-INPUT", b"BRANCH-NAME"):
        assert word not in left
    assert b"STUB-KEPT" in left and b"STEER" in left
    assert record.items("branch")["named"] == {"head": u[5], "color": 1}
    found = record.operation("k")
    assert found is not None and (found.kind, found.state, found.facts) == ("rewind", "purged", {})
    assert purge(record, ["a"])
    assert b"STEER" not in raw(record.folder)       # it is shown only in the reply it arrived in


def test_a_purge_beside_an_open_reader_is_finished_later(record: Record) -> None:
    _turns(record, 10)
    reader = sqlite3.connect(record.path, isolation_level=None)
    reader.execute("BEGIN")
    reader.execute("SELECT count(*) FROM node").fetchone()
    assert purge(record, ["a4"]) is False
    assert record.items("clean")
    assert clean(record) is False
    assert b"answer-004" in raw(record.folder)
    reader.close()
    assert clean(record) is True
    assert record.items("clean") == {}
    assert b"answer-004" not in raw(record.folder)


def test_a_purge_on_a_full_disk_is_finished_later(record: Record, monkeypatch: pytest.MonkeyPatch) -> None:
    _turns(record, 5)

    def full(mode: str) -> tuple[int, int, int]:
        raise sqlite3.OperationalError("database or disk is full")
    monkeypatch.setattr(record, "_fold", full)
    assert purge(record, ["a2"]) is False
    monkeypatch.undo()
    assert clean(record) is True
    assert b"answer-002" not in raw(record.folder)


def test_nothing_is_written_into_a_purged_message(record: Record) -> None:
    """Its reply may still be running: the writer is told, and leaves no text behind."""
    user(record, "u", "x")
    node = reply(record, "a")
    number = call(record, node, "c", {})
    with record.write() as w:
        idx = w.open_part(node, "text")
    assert purge(record, ["a"])
    writes = (lambda w: w.add_text(node, idx, "late", 0), lambda w: w.close_part(node, idx, "late"),
              lambda w: w.part(node, "text", "late"), lambda w: w.body(number, OUTPUT, "late"),
              lambda w: w.set(number, status="done"), lambda w: w.node("d", "code", caller=node, brief="late"),
              lambda w: w.set(node, hidden=False))
    for write in writes:
        with pytest.raises(Purged, match="[ac]"):
            with record.write() as w:
                write(w)
    assert b"late" not in raw(record.folder)
    user(record, "v", "goes on")        # the chain runs through it
    assert texts(record) == ["x", "goes on"]


def test_nothing_made_from_a_purged_message_is_written_after_the_purge(record: Record) -> None:
    """A title, a summary and a shortened result take a while to make; the purge may come meanwhile."""
    said = user(record, "u", "x")
    answer = reply(record, "a")
    number = call(record, answer, "c", {})
    with record.write() as w:
        note = w.node("s", "llm", kind="summary", status="running", attrs={"first": said, "last": said})
    assert purge(record, ["u", "c"])
    writes = (lambda w: w.put("field", "title", "late", node=said),
              lambda w: w.part(note, "text", "late"), lambda w: w.set(note, status="done"))
    for write in writes:
        with pytest.raises(Purged, match="[us]"):
            with record.write() as w:
                write(w)
    with record.write() as w:
        w.view(answer, {number: ("cleared", "late")})
    assert b"late" not in raw(record.folder)
    with record.write() as w:
        w.put("field", "title", None, node=said)        # to remove a value is always right


def test_a_purge_takes_what_a_repair_kept(record: Record) -> None:
    """The damaged file stays beside the repaired one, with the text of every message."""
    _turns(record, 5)
    record.rest()
    repair(record.folder)
    assert purge(record, ["a2"])
    assert b"answer-002" not in raw(record.folder)
    assert b"answer-003" in raw(record.folder)


def test_a_clean_alone_is_closed_again(record: Record, monkeypatch: pytest.MonkeyPatch) -> None:
    from openprogram.state.store.record import database
    user(record, "u", "x")
    with record.write() as w:
        w.forget_text()
    record.rest()
    record.close()
    monkeypatch.setattr(database, "REST_AFTER", 0.05)
    assert clean(record)
    end = time.monotonic() + 10
    while os.path.exists(record._journal) and time.monotonic() < end:
        time.sleep(0.01)
    assert not os.path.exists(record._journal)


def test_a_purge_that_was_killed_is_finished_by_the_next_process(record: Record, monkeypatch: pytest.MonkeyPatch) -> None:
    _turns(record, 5)

    def killed(record: Record) -> bool:
        raise KeyboardInterrupt
    monkeypatch.setattr(removal, "clean", killed)
    with pytest.raises(KeyboardInterrupt):
        purge(record, ["a2"])
    monkeypatch.undo()
    record.close()
    after = Record(record.folder)
    assert after.items("clean")
    assert clean(after) is True
    assert b"answer-002" not in raw(record.folder)
    after.close()


def test_a_purge_takes_the_files_nobody_else_names(record: Record) -> None:
    with record.write() as w:
        a, b = w.node("a", "user"), w.node("b", "user")
        only = w.file(a, b"only a", name="only.txt")
        both = w.file(a, b"both", name="both.txt")
        w.file(b, b"both", name="both.txt")
    assert purge(record, ["a"])
    assert not record.files.path(only).exists() and record.files.path(both).exists()
    assert purge(record, ["b"])
    assert not record.files.path(both).exists()


def test_the_old_form_of_the_conversation_goes_with_a_purge(record: Record, root: Path) -> None:
    before = root.parent / "conversations-before" / "test"
    before.mkdir(parents=True)
    (before / "messages.jsonl").write_text("old text", encoding="utf-8")
    user(record, "a", "x")
    assert purge(record, ["a"])
    assert not before.exists()


def test_files_of_writes_that_never_finished(record: Record) -> None:
    with record.write() as w:
        named = w.file(w.node("a", "user"), b"named")
    left = record.keep(b"left behind")
    young = record.keep(b"about to be named")
    old = 1_000_000_000
    os.utime(left.temporary, (old, old))
    os.utime(record.files.path(named), (old, old))
    assert sweep_files(record) == 1
    assert not os.path.exists(left.temporary)
    assert os.path.exists(young.temporary) and record.files.path(named).exists()


# -- a whole conversation ------------------------------------------------------


def test_a_removed_conversation_is_read_only_until_it_is_restored(record: Record) -> None:
    user(record, "a", "x")
    remove(record)
    with pytest.raises(Deleted):
        user(record, "b", "y")
    assert texts(record) == ["x"]
    restore(record)
    user(record, "b", "y")
    assert texts(record) == ["x", "y"]


def test_a_deleted_conversation(record: Record, root: Path) -> None:
    before = root.parent / "conversations-before" / "test"
    before.mkdir(parents=True)
    user(record, "a", "x")
    with record.write() as w:
        w.put("source", "agent", {"id": "thread-7"})
    assert delete(record) is True
    assert not Path(record.folder).exists() and not before.exists()
    assert list((root / ".trash").iterdir()) == []
    assert is_deleted(root, "test")
    assert b"thread-7" in raw(root / ".deleted")        # so that no import of that thread brings it back
    for use in (lambda: user(record, "b", "y"), record.screen, lambda: open_record("test", root=root),
                lambda: open_record("test", create=True, root=root)):
        with pytest.raises(Deleted):
            use()
    assert not (root / "test" / "record.sqlite").exists()


def test_a_damaged_conversation_can_be_deleted(record: Record, root: Path) -> None:
    user(record, "a", "x")
    record.rest()
    Path(record.path).write_bytes(b"no database" * 1000)
    assert delete(record) is True
    assert not Path(record.folder).exists() and is_deleted(root, "test")


def test_a_deletion_that_was_interrupted_is_finished(record: Record, root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    user(record, "a", "x")
    monkeypatch.setattr(removal, "_empty", lambda record: False)
    assert delete(record) is False
    monkeypatch.undo()
    assert Path(record.folder).exists()
    with pytest.raises(Deleted):
        user(record, "b", "y")
    monkeypatch.setattr(removal, "remove_tree", lambda folder: (_ for _ in ()).throw(PermissionError()))
    assert finish_deletions(root) == 1
    monkeypatch.undo()
    assert not Path(record.folder).exists()
    assert finish_deletions(root) == 0
    assert list((root / ".trash").iterdir()) == []


def test_a_conversation_put_back_from_a_backup_stays(record: Record, root: Path, tmp_path: Path) -> None:
    user(record, "a", "x")
    copy(record, tmp_path / "backup.sqlite")
    assert delete(record)
    put_in_place(tmp_path / "backup.sqlite", record.path)
    assert finish_deletions(root) == 0
    assert texts(open_record("test", root=root)) == ["x"]
    assert not is_deleted(root, "test")


# -- forks ---------------------------------------------------------------------


def test_a_fork_has_the_history_and_its_own_life(record: Record, root: Path) -> None:
    _turns(record, 4)
    u = [row.n for row in record.structure() if row.role == "user"]
    first = summary(record, "s", u[0], u[1], "S")
    with record.write() as w:
        kept = w.file(u[2], b"attached", name="a.txt")
        w.put("x.stars", "u2", 5, node=u[2])
        w.put("x.stars", "u3", 1, node=u[3])
        w.put("prompt", "p", "system")
        w.put("field", "title", "of the source")
        w.operation("k", "rewind")
        w.set(u[1], hidden=True)
    new = fork(record, "a2", "copy")
    assert texts(new) == ["S", "answer-001", texts(record)[2], "answer-002"]
    rows = {row.id: row for row in new.structure()}
    assert set(rows) == {"u0", "a0", "c0", "u1", "a1", "c1", "u2", "a2", "c2", "s"}
    assert rows["s"].n == first and rows["u1"].status == "purged"
    assert b"typed-001" not in raw(new.folder)          # what was withdrawn does not travel
    assert new.files.read(kept) == b"attached"
    assert new.items("x.stars") == {"u2": 5} and new.items("prompt") == {"p": "system"}
    assert set(new.items("field")) == {"id", "created", "forked_from"} and new.items("op") == {}
    user(new, "u9", "own", )
    assert texts(record)[-1] == "answer-003"
    assert purge(record, ["u2"]) and new.files.read(kept) == b"attached"
    content(new)


def test_a_fork_of_a_running_reply_ends_it(record: Record) -> None:
    node = reply(record, "a")
    number = call(record, node, "c", {})
    with record.write() as w:
        idx = w.open_part(node, "text")
        w.add_text(node, idx, "so far", 0)
        w.add_text(number, PRINTED, "printed", 0)
    new = fork(record, "a", "copy")
    assert new.unfinished() == [] and new.live("a") == {}
    *_, part = new.parts("a")
    assert (part.text, part.open, part.attrs) == ("so far", False, {"cut": True})
    found = new.node("c")
    assert found is not None and (found.status, found.output) == ("interrupted", "printed")
    assert record.live("a") == {idx: ("so far", 0)}


def test_a_fork_while_the_reply_goes_on(record: Record, monkeypatch: pytest.MonkeyPatch) -> None:
    """A part that ends between two reads of the fork is copied open with its pieces, or whole, never empty."""
    for ends_after in range(1, 9):
        node = reply(record, f"a{ends_after}", branch=f"b{ends_after}")
        with record.write() as w:
            idx = w.open_part(node, "text")
            w.add_text(node, idx, "so far", 0)
        reads = []
        real = record.read

        def read(fn: Any, *, long: bool = False) -> Any:
            found = real(fn, long=long)
            reads.append(1)
            if len(reads) == ends_after:                        # noqa: B023
                with record.write() as w:
                    w.close_part(node, idx, "so far and on")    # noqa: B023
            return found
        monkeypatch.setattr(record, "read", read)
        new = fork(record, f"a{ends_after}", f"copy{ends_after}")
        monkeypatch.undo()
        part, = new.parts(f"a{ends_after}")
        assert (part.text, part.open) in {("so far", False), ("so far and on", False)}


def test_a_purge_during_a_fork_leaves_no_copy(record: Record, root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Whoever asked for the copies before the purge was not told of this one."""
    _turns(record, 3)
    original = record.read
    purged = []

    def read(fn: Any, *, long: bool = False) -> Any:
        found = original(fn, long=long)
        if isinstance(found, tuple) and isinstance(found[0], dict) and not purged:
            purged.append(1)
            purge(record, ["a1"])
        return found
    monkeypatch.setattr(record, "read", read)
    with pytest.raises(Purged):
        fork(record, "a2", "copy")
    assert purged and not (root / "copy").exists()
    monkeypatch.undo()
    assert texts(fork(record, "a2", "copy"))[-1] == "answer-002"


def test_a_fork_of_a_shortened_history_is_still_asked_for(record: Record) -> None:
    """The withdrawn message itself does not travel, but the summary that was written from it does."""
    said = [user(record, f"u{i}", f"plain {i}") for i in range(3)]
    answer = reply(record, "a")
    number = call(record, answer, "c", {})
    later = reply(record, "b")
    summary(record, "s", said[0], said[1], "SUMMARY")
    with record.write() as w:
        w.view(later, {number: ("cleared", "STUB")})
        for node in (said[1], answer):      # what a hidden message called is withdrawn with it
            w.set(node, hidden=True)
    new = fork(record, "b", "copy")
    assert texts(new) == ["SUMMARY", "plain 2", ""]
    assert b"STUB" not in raw(new.folder)
    assert {row.id for row in new.structure() if row.status == "purged"} == {"u1", "a", "c"}
    assert copies_of(record, ["u1", "u2", "c"]) == {"copy": ["u1", "u2"]}
    assert purge(new, ["u1"])
    assert b"SUMMARY" not in raw(new.folder)
    assert copies_of(record, ["u1"]) == {}


def test_a_copy_that_cannot_be_read_is_named(record: Record) -> None:
    user(record, "a", "x")
    new = fork(record, "a", "copy")
    with new.write() as w:
        w.put("format", "tides", {"needs": "read", "since": "9.1"})
    assert copies_of(record, ["a"]) == {"copy": ["a"]}


def test_a_fork_takes_no_name_that_is_used(record: Record, root: Path) -> None:
    user(record, "a", "x")
    user(open_record("used", create=True, root=root), "b", "y")
    with pytest.raises(FileExistsError):
        fork(record, "a", "used")
    with pytest.raises(LookupError):
        fork(record, "nobody", "copy")
    assert record.items("fork") == {} and not (root / "copy").exists()


def test_a_purge_can_name_every_copy(record: Record, root: Path) -> None:
    user(record, "a", "x")
    user(record, "b", "y")
    child = fork(record, "b", "child")
    grandchild = fork(child, "a", "grandchild")
    assert copies_of(record, ["a", "b"]) == {"child": ["a", "b"], "grandchild": ["a"]}
    assert copies_of(grandchild, ["a", "b"]) == {"child": ["a", "b"], "test": ["a", "b"]}
    delete(child)           # what is behind a deleted one is still found
    assert copies_of(record, ["a", "b"]) == {"grandchild": ["a"]}
    assert copies_of(grandchild, ["a"]) == {"test": ["a"]}
    purge(grandchild, ["a"])
    assert copies_of(record, ["a"]) == {}


def test_a_fork_whose_creation_failed_is_passed_over(record: Record) -> None:
    user(record, "a", "x")
    with record.write() as w:
        w.put("fork", "never", {"node": "a"})
    assert copies_of(record, ["a"]) == {}


# -- export --------------------------------------------------------------------


def test_an_export_comes_back_the_same(record: Record, root: Path, tmp_path: Path) -> None:
    from openprogram.state.store.record import import_record
    _turns(record, 5)
    u = [row.n for row in record.structure() if row.role == "user"]
    summary(record, "s", u[0], u[1], "S")
    chance = random.Random(1)
    big = "".join(chr(chance.randrange(0x4E00, 0x9FFF)) for _ in range(700_000))
    with record.write() as w:
        w.file(u[2], b"attached", name="a.txt", type="text/plain")
        w.part(u[2], "x.odd", "half \ud83d\0", attrs={"n": 2**70})
        w.put("field", "title", "T")
        w.put("x.stars", "u2", 5, node=u[2])
        w.put("op", "k", {"kind": "rewind"})
        w.put("source", "agent", {"id": "thread"})
        w.set(u[3], hidden=True, attrs={"a": 1})
        w.body(u[4], OUTPUT, big)
    path = export(record, tmp_path / "out", withdrawn=True)
    assert path.name == "record.jsonl"
    assert b"thread" not in path.read_bytes()
    assert len(list((tmp_path / "out" / "files").iterdir())) == 1       # the large text is in its line
    new = import_record(tmp_path / "out", "other", root=root)
    assert new.session_id == "other"
    assert new.items("op") == new.items("source") == {} and new.items("field")["title"] == "T"

    def told(record: Record) -> list[object]:
        return [(message.node.id, message.node.bodies, message.node.attrs, message.node.hidden, message.node.status,
                 [(part.idx, part.type, part.text, part.attrs, part.file) for part in message.parts])
                for message in record.walk()]
    assert told(new) == told(record)
    assert texts(new) == texts(record)
    with pytest.raises(FileExistsError):
        import_record(tmp_path / "out", "other", root=root)


def test_an_export_leaves_out_what_was_withdrawn(record: Record, root: Path, tmp_path: Path) -> None:
    from openprogram.state.store.record import import_record
    _turns(record, 3)
    node = {row.id: row.n for row in record.structure()}
    with record.write() as w:
        w.file(node["u1"], b"withdrawn-file", name="secret-name.txt")
        w.put("x.stars", "u1", "withdrawn-star", node=node["u1"])
        for id in ("u1", "a1", "c1"):
            w.set(node[id], hidden=True)
    export(record, tmp_path / "out")
    left = raw(tmp_path / "out")
    for word in (b"typed-001", b"secret-001", b"answer-001", b"withdrawn-file", b"secret-name", b"withdrawn-star"):
        assert word not in left
    new = import_record(tmp_path / "out", "other", root=root)
    assert texts(new) == texts(record)
    assert [row.n for row in new.structure()] == [row.n for row in record.structure()]


def test_an_export_leaves_out_what_was_made_from_the_withdrawn(record: Record, tmp_path: Path) -> None:
    said = [user(record, f"u{i}", f"plain {i}") for i in range(3)]
    answer = reply(record, "a")
    number = call(record, answer, "c", {"command": "CALLED"})
    result(record, number, "RESULT")
    later = reply(record, "b")
    summary(record, "s1", said[0], said[0], "KEPT-SUMMARY")
    summary(record, "s2", said[0], said[1], "LOST-SUMMARY")
    with record.write() as w:
        w.view(later, {number: ("cleared", "STUB")})
        w.put("branch", "named", {"head": later, "name": "BRANCH-NAME", "name_from": said[1]})
        w.set(said[1], hidden=True)
        w.set(answer, hidden=True)      # a rewind hides the messages; what they called goes with them
    text = export(record, tmp_path / "out").read_text(encoding="utf-8")
    assert "KEPT-SUMMARY" in text
    for word in ("CALLED", "RESULT", "STUB", "LOST-SUMMARY", "BRANCH-NAME"):
        assert word not in text
    assert "STUB" in export(record, tmp_path / "all", withdrawn=True).read_text(encoding="utf-8")


@pytest.mark.parametrize(("change", "message"), [
    ({"predecessor": 2}, "does not follow"), ({"role": None}, "cannot|can read"), ({"n": "x"}, "wrong"),
    ({"parts": [{"idx": 0}]}, "wrong"), ({"parts": 5}, "wrong"), ({"bodies": {"x": 1}}, "invalid literal"), ({"attrs": 5, "id": {}}, "wrong"),
])
def test_an_export_that_was_changed_by_hand(
        record: Record, root: Path, tmp_path: Path, change: dict[str, Any], message: str) -> None:
    """It comes from somebody else: a circle of messages would never end, and nothing is left of what failed."""
    user(record, "a", "x")
    user(record, "b", "y")
    path = export(record, tmp_path / "out")
    lines = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    for line in lines:
        if line.get("node", {}).get("n") == 1:
            line["node"].update(change)
    path.write_text("".join(json.dumps(line) + "\n" for line in lines), encoding="utf-8")
    with pytest.raises(ValueError, match=message):
        import_record(tmp_path / "out", "b", root=root)
    assert not (root / "b").exists()


def test_an_import_leaves_what_was_there(record: Record, root: Path, tmp_path: Path) -> None:
    user(record, "a", "x")
    path = export(record, tmp_path / "out")
    draft = open_record("draft", create=True, root=root)
    with draft.write() as w:
        w.put("field", "model", "m")        # settings from before the first message
    with pytest.raises(FileExistsError):
        import_record(tmp_path / "out", "draft", root=root)
    with pytest.raises(FileExistsError):
        fork(record, "a", "draft")
    assert draft.item("field", "model") == "m"
    path.write_text(path.read_text(encoding="utf-8") + json.dumps({"item": {
        "space": "format", "key": "tides", "value": {"needs": "write", "since": "9.1"}}}) + "\n", encoding="utf-8")
    with pytest.raises(NeedsNewer, match=r"tides.*9\.1"):
        import_record(tmp_path / "out", "b", root=root)
    assert not (root / "b").exists()


def test_a_wrong_export_leaves_nothing(record: Record, root: Path, tmp_path: Path) -> None:
    from openprogram.state.store.record import import_record
    with record.write() as w:
        stored = w.file(w.node("a", "user"), b"attached")
    path = export(record, tmp_path / "out")
    (tmp_path / "out" / "files" / stored).write_bytes(b"something else")
    with pytest.raises(ValueError, match="not the file"):
        import_record(tmp_path / "out", "b", root=root)
    assert not (root / "b").exists()
    lines = path.read_text(encoding="utf-8").replace(stored, "../../../escape")
    path.write_text(lines, encoding="utf-8")
    with pytest.raises(ValueError, match="stored file"):
        import_record(tmp_path / "out", "c", root=root)
    path.write_text('{"openprogram_record":99}\n', encoding="utf-8")
    with pytest.raises(ValueError, match="version"):
        import_record(tmp_path / "out", "d", root=root)
    assert not list(root.glob("[cd]"))
