"""Torn journals, torn folds and damaged pages. Every place in the long form, a sample in the short one."""
from __future__ import annotations

import mmap
import os
import random
import sqlite3
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from openprogram.state.store.record import Damaged, Record, copy, database, open_record, put_in_place, repair, salvage
from tests.support.conversation_record import build, content, reply, summary, texts, user
from tests.support.record_damage import PAGE, Journal, damage, salvage_runs, tear_fold, tear_journal, whole_record


@pytest.fixture
def journal(root: Path) -> Journal:
    return Journal(root / "source")


@pytest.fixture
def whole(root: Path) -> Path:
    return whole_record(root)


def test_a_torn_journal_leaves_a_whole_beginning(journal: Journal, root: Path) -> None:
    places = journal.places()
    tear_journal(journal, root / "torn", sorted({*random.Random(2).sample(places, 60), places[-1]}))


def test_a_torn_fold_loses_nothing(journal: Journal, root: Path) -> None:
    tear_fold(journal, root / "torn", 60)


# -- damaged pages -------------------------------------------------------------


def test_one_damaged_page_costs_little(whole: Path, root: Path) -> None:
    lost = salvage_runs(whole, root, 1, 6)
    # The rule for each run is in salvage_runs(). A page of nodes holds eleven, so their average needs the long form.
    assert lost["body"] <= 5, lost


def test_nothing_is_lost_from_a_whole_file(root: Path) -> None:
    record = open_record("whole", create=True, root=root)
    build(record, 0.5, calls=40)
    node = reply(record, "last")
    with record.write() as w:
        w.file(node, b"attached", name="a.txt")
        w.set(node, attrs={"long": os.urandom(9000).hex()})
        w.put("field", "title", "T")
        w.add_text(node, w.open_part(node, "text"), "so far", 0)
    report = salvage(record.path, root / "saved")       # most of it is only in the journal
    assert report.lost == []
    assert content(Record(root / "saved")) == content(record)


def test_a_lost_root_page_is_no_loss_of_rows(whole: Path, root: Path) -> None:
    """SQLite finds nothing below a damaged root page; the rows are all there."""
    connection = sqlite3.connect(f"file:{whole}?immutable=1", uri=True)
    roots = dict(connection.execute("SELECT name, rootpage FROM sqlite_schema WHERE rootpage > 0"))
    connection.close()
    path = damage(whole, root / "broken" / "record.sqlite", [roots["body"] - 1, roots["node"] - 1], random.Random(1))
    with pytest.raises(Damaged):
        Record(path.parent).chain()
    report = salvage(path, root / "saved")
    assert report.lost == []


def test_a_length_no_frame_can_have(record: Record) -> None:
    from openprogram.state.store.record.packing import frame
    with record.write() as w:
        node = w.node("c", "code")
        w.body(node, 0, "whole")
    head = bytearray(frame("x" * 70_000))
    head[4] = head[4] & 0x1F | 0xE0     # the length takes eight bytes
    head[5:13] = b"\xff" * 6 + b"\0\0"
    with record.write() as w:
        w.sql("INSERT INTO body VALUES(?, 'text', 1, ?)", (node * 16 + 1, bytes(head)))
    with pytest.raises(Damaged):
        record.node("c")
    repair(record.folder)
    found = record.node("c")
    assert found is not None and found.bodies == {0: "whole"}


def test_a_repair_after_one_that_was_killed(record: Record) -> None:
    user(record, "a", "x")
    record.rest()
    salvage(record.path, Path(record.folder) / "salvaged")
    assert repair(record.folder).rows["node"] == 1
    assert texts(record) == ["x"]
    assert not (Path(record.folder) / "salvaged").exists()


@pytest.mark.parametrize("where", ["middle", "end"])
def test_a_repair_keeps_the_conversation_connected(record: Record, where: str) -> None:
    """One page holds some forty nodes that follow each other; their texts are elsewhere and are not lost."""
    first = user(record, "u0", "text 0")
    summary(record, "s", first, first, "S")
    for i in range(1, 200):
        user(record, f"u{i}", f"text {i}")
    record.rest()
    path = Path(record.path)
    page = path.read_bytes().index(b"u100user" if where == "middle" else b"u199user") // PAGE
    damage(path, path, [page], random.Random(1))
    assert record.is_whole() is False
    lost = repair(record.folder).lost
    assert record.is_whole() is True
    assert 0 < len(lost) < 60
    assert [node.depth for node in record.chain(to_summary=False)] == list(range(1, 201))
    assert texts(record) == ["S", *(f"text {i}" for i in range(1, 200))]
    user(record, "after", "goes on")
    assert sum("damaged" in name for name in os.listdir(record.folder)) == 1


def test_a_replacement_that_is_refused_keeps_what_was_written_since(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Windows refuses to replace a file another program has open. The last writes are only in its journal then."""
    record = Record(tmp_path / "one", create=True)
    with record.write() as w:
        w.put("field", "title", "first")
    copy(record, tmp_path / "backup.sqlite")
    with record.write() as w:
        w.put("field", "title", "second")
    record.close()
    replace = database.replace_file

    def refused(source: str, target: str) -> None:
        if target == record.path:
            raise PermissionError("another program has it open")
        replace(source, target)
    monkeypatch.setattr(database, "replace_file", refused)
    with pytest.raises(PermissionError):
        put_in_place(tmp_path / "backup.sqlite", record.path)
    monkeypatch.undo()
    assert record.item("field", "title") == "second"
    record.close()
    put_in_place(tmp_path / "backup.sqlite", record.path)
    assert Record(record.folder).item("field", "title") == "first"
    assert not [path for path in Path(record.folder).iterdir() if path.suffix == ".old"]


@pytest.mark.skipif(os.name != "nt", reason="only Windows keeps a file from being cut while it is mapped")
def test_a_record_opens_while_the_process_that_was_killed_over_it_is_ending(tmp_path: Path) -> None:
    code = ("import os, sys; from openprogram.state.store.record import Record\n"
            "with Record(sys.argv[1], create=True).write() as w: w.put('field', 'title', 'kept')\nos._exit(1)")
    folder = tmp_path / "one"
    subprocess.run([sys.executable, "-c", code, str(folder)], env={**os.environ, "PYTHONPATH": str(Path(__file__).parents[4])}, check=False)
    with open(folder / "record.sqlite-shm", "r+b") as handle:
        view = mmap.mmap(handle.fileno(), 0)    # as the memory of a process that ends goes after its locks
    ends = threading.Timer(0.3, view.close)
    ends.start()
    assert Record(folder).item("field", "title") == "kept"
    ends.join()
