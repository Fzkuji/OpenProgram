"""A backup has every conversation whole while others write, and a restore meets nothing of what was there before."""
from __future__ import annotations

import io
import json
import os
import sqlite3
import subprocess
import sys
import tarfile
import textwrap
import threading
import time
import tracemalloc
from pathlib import Path

import pytest

from openprogram.operations import backup
from openprogram.state.store.record import close_all, copy, open_record, purge
from openprogram.state.store.record.files import Files
from tests.support.conversation_record import texts, user

ROOT = Path(__file__).resolve().parents[3]


@pytest.fixture
def state(tmp_path, monkeypatch) -> Path:
    place = tmp_path / "state"
    place.mkdir()
    monkeypatch.setattr("openprogram.state.paths.get_state_dir", lambda: place)
    yield place
    close_all()


def _restored(archive: Path, target: Path) -> Path:
    target.mkdir(exist_ok=True)
    backup.restore_archive(archive, target)
    return target


def _whole(folder: Path) -> sqlite3.Connection:
    """The record, after a check that SQLite finds nothing wrong and that every file it names has its content."""
    db = sqlite3.connect(f"file:{folder / 'record.sqlite'}?mode=ro", uri=True)
    assert db.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
    for stored, size in db.execute("SELECT stored, size FROM file"):
        assert (folder / "files" / stored).stat().st_size == size, stored
    return db


WRITER = textwrap.dedent(
    """
    import sys
    from pathlib import Path
    from openprogram.state.store.record import open_record, purge
    root, tag = Path(sys.argv[1]), sys.argv[2]
    own, shared = open_record(tag, create=True, root=root), open_record("shared", create=True, root=root)
    print("ready", flush=True)
    number = 0
    while not (root.parent / "stop").exists():
        for record in (own, shared):
            id = f"{tag}-{number}"
            kept = record.files.keep(f"file of {id}".encode() * 50, name="n.txt")
            with record.write() as w:
                node = w.node(id, "user", predecessor=w.head(tag))
                w.part(node, "text", id)
                w.file(node, kept)
                w.advance(tag, node)
            if number % 5 == 4:
                purge(record, [f"{tag}-{number - 4}"])
        number += 1
    print(number, flush=True)
    """
)


def test_a_backup_beside_two_writers_has_whole_records_and_they_lose_nothing(state, tmp_path):
    root = state / "conversations"
    env = {**os.environ, "HOME": str(tmp_path), "PYTHONPATH": str(ROOT)}
    writers = [subprocess.Popen([sys.executable, "-c", WRITER, str(root), tag], stdout=subprocess.PIPE, text=True, cwd=ROOT, env=env)
               for tag in ("one", "two")]
    try:
        assert [writer.stdout.readline() for writer in writers] == ["ready\n"] * 2
        archives = []
        for number in range(3):
            time.sleep(0.3)
            archives.append(backup.create_backup(label=str(number)))
    finally:
        (state / "stop").touch()
    counts = [int(writer.communicate(timeout=60)[0]) for writer in writers]
    assert [writer.returncode for writer in writers] == [0, 0]
    assert min(counts) > 5, "they wrote while the backups were made"

    def branch(db, tag: str) -> list[str]:
        """What the branch of this writer says: from the first to the last without a gap, and purged ones emptied."""
        ids = [id for id, in db.execute("SELECT id FROM node WHERE id LIKE ? ORDER BY n", (f"{tag}-%",))]
        assert ids == [f"{tag}-{number}" for number in range(len(ids))]
        return ids

    for tag, count in zip(("one", "two"), counts):
        assert len(branch(_whole(root / tag), tag)) == count
        assert len(branch(_whole(root / "shared"), tag)) == count
    seen = 0
    for number, archive in enumerate(archives):
        there = _restored(archive, tmp_path / f"restored-{number}") / "conversations"
        found = sum(len(branch(_whole(there / name), tag))
                    for name, tag in (("one", "one"), ("two", "two"), ("shared", "one"), ("shared", "two")))
        assert found >= seen
        seen = found
    assert seen > 0
    assert not list((state / "backups").glob(".holding-*"))


def test_a_purge_while_a_record_is_copied_takes_no_file_from_the_copy(state, monkeypatch):
    """The copy that lost a file is made again, once: a file that was lost before does not hold it up."""
    record = open_record("s", create=True, root=state / "conversations")
    for id in ("a", "b", "c"):
        node = user(record, id, id)
        with record.write() as w:
            w.file(node, f"file of {id}".encode())
    lost = record.read(lambda db: db.execute("SELECT stored FROM file ORDER BY node").fetchall())[2][0]
    record.files.path(lost).unlink()
    real, calls = Files.share, []

    def share(self, stored, other):
        if not calls:
            other = threading.Thread(target=purge, args=(record, ["a"]))
            other.start()
            other.join(20)
            assert not other.is_alive(), "it does not wait for the copy"
        calls.append(stored)
        real(self, stored, other)

    monkeypatch.setattr(Files, "share", share)
    target = state / "copy"
    target.mkdir()
    copy(record, target / "record.sqlite", files=True)
    db = sqlite3.connect(target / "record.sqlite")
    named = {stored for stored, in db.execute("SELECT stored FROM file")}
    db.close()
    assert len(named) == 2 and named - {lost} <= set(os.listdir(target / "files"))
    assert len(calls) <= 3 + 2 + 2


def test_an_attached_database_is_archived_byte_for_byte(state, tmp_path):
    """It is somebody's file, named by its content, and not one of ours to fold or to copy page by page."""
    made = tmp_path / "theirs.sqlite"
    with sqlite3.connect(made) as db:
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("CREATE TABLE t(x)")
        db.execute("INSERT INTO t VALUES('here')")
    db.close()
    content = made.read_bytes()
    record = open_record("s", create=True, root=state / "conversations")
    node = user(record, "a", "a")
    with record.write() as w:
        stored = w.file(node, content, name="theirs.sqlite")
    undo = Path(record.folder) / "file-undo" / "turn"
    undo.mkdir(parents=True)
    (undo / "0123_x.db").write_bytes(content)
    there = _restored(backup.create_backup(), tmp_path / "restored") / "conversations" / "s"
    assert (there / "files" / stored).read_bytes() == content == (there / "file-undo/turn/0123_x.db").read_bytes()


@pytest.mark.parametrize("name", ["server.log", "x.lock", "old.bak", "a.pid", "b.db"])
def test_an_attachment_is_archived_whatever_its_extension(state, tmp_path, name):
    folder = state / "conversations" / "s"
    record = open_record("s", create=True, root=folder.parent)
    kept = record.keep(b"what the owner sent", name=name)
    with record.write() as w:
        w.file(w.node("u1", "user"), kept)
    close_all()
    there = _restored(backup.create_backup(), tmp_path / "there") / "conversations" / "s"
    assert (there / "files" / kept.stored).read_bytes() == b"what the owner sent"


def test_a_file_that_a_purge_takes_while_it_is_linked_does_not_leave_the_conversation_out(state, monkeypatch, tmp_path):
    record = open_record("s", create=True, root=state / "conversations")
    kept = record.keep(b"gone soon", name="a.txt")
    with record.write() as w:
        w.file(w.node("u1", "user"), kept)

    def link(source, target, **_more):
        os.unlink(source)
        raise FileNotFoundError(source)
    monkeypatch.setattr("openprogram.state.store.record.files.os.link", link)
    there = _restored(backup.create_backup(), tmp_path / "there") / "conversations" / "s"
    assert (there / "record.sqlite").exists()


def _killed_with_a_journal(folder: Path, id: str) -> None:
    """Leave the record as a killed process does: its last message is only in the journal."""
    script = ("import os, sys; from pathlib import Path; from openprogram.state.store.record import open_record; "
              "from tests.support.conversation_record import user; "
              "record = open_record(sys.argv[1], root=Path(sys.argv[2])); "
              "user(record, sys.argv[3], 'only in the journal', durable=True); os._exit(0)")
    subprocess.run([sys.executable, "-c", script, folder.name, str(folder.parent), id], cwd=ROOT, check=True, timeout=60)
    assert (folder / "record.sqlite-wal").stat().st_size > 0


def test_a_restored_record_never_meets_the_journal_that_was_there(state):
    root = state / "conversations"
    record = open_record("s", create=True, root=root)
    user(record, "a", "first")
    with record.write() as w:
        stored = w.file(w.find("a"), b"attached")
    archive = backup.create_backup()
    user(record, "b", "second")
    record.files.path(stored).write_bytes(b"spoilt..")      # the archive has the right one
    close_all()
    _killed_with_a_journal(root / "s", "c")

    # A conversation this process has open is the restored one too, from the next read on.
    held = open_record("s", root=root)
    assert texts(held) == ["first", "second", "only in the journal"]
    assert "conversations/s/record.sqlite" in backup.restore_archive(archive, state)
    assert texts(held) == ["first"] and held.files.read(stored) == b"attached"
    assert not (root / "s" / "record.sqlite-wal").exists() or b"only in the journal" not in (root / "s" / "record.sqlite-wal").read_bytes()
    user(held, "d", "after it")
    assert texts(open_record("s", root=root)) == ["first", "after it"]


def test_the_lists_and_the_search_say_what_was_restored(state):
    from openprogram.state.store.session.session_store import SessionStore

    store = SessionStore(state / "projects")
    store.create_session("s", "main", title="Before")
    store.append_message("s", {"id": "u1", "role": "user", "content": "the zircon"})
    archive = backup.create_backup()
    store.append_message("s", {"id": "u2", "role": "user", "content": "the quartz", "predecessor": "u1"})
    store.update_session("s", title="After")
    store.create_session("later", "main", title="Later")
    assert [hit["session_id"] for hit in store.search_messages("quartz")] == ["s"]
    backup.restore_archive(archive, state)
    assert store.listed_session("s")["title"] == "Before"
    assert store.listed_session("later")["title"] == "Later"
    assert store.search_messages("quartz") == []
    assert [hit["session_id"] for hit in store.search_messages("zircon")] == ["s"]
    store.close()


def test_a_damaged_conversation_does_not_keep_the_others_out_of_the_list(state):
    from openprogram.state.store.session.session_store import SessionStore

    store = SessionStore(state / "projects")
    for id in ("a", "b"):
        store.create_session(id, "main", title=f"About {id}")
        store.append_message(id, {"id": "u1", "role": "user", "content": id})
    store.close()
    close_all()
    damaged = state / "conversations" / "a" / "record.sqlite"
    whole = damaged.read_bytes()
    damaged.write_bytes(whole[:100] + b"noise" * (len(whole) // 5))
    archive = backup.create_backup()
    for left in (state / "conversations" / "b").rglob("*"):
        if left.is_file():
            left.unlink()
    (state / "catalog.sqlite").unlink()
    backup.restore_archive(archive, state)
    store = SessionStore(state / "projects")
    assert store.listed_session("b")["title"] == "About b"
    assert damaged.read_bytes()[100:200] == (b"noise" * 20)
    store.close()


def test_a_restore_that_fails_puts_back_what_only_the_journal_had(state, monkeypatch):
    root = state / "conversations"
    for name in ("s", "z"):
        user(open_record(name, create=True, root=root), "a", "first")
    archive = backup.create_backup()
    close_all()
    _killed_with_a_journal(root / "s", "b")
    from openprogram.state.store.record import delete
    delete(open_record("z", root=root))
    real = backup._publish_restored

    def failing(target, payload, *, root):
        real(target, payload, root=root)
        if target.parent.name == "z":
            raise OSError("full")

    monkeypatch.setattr(backup, "_publish_restored", failing)
    with pytest.raises(backup.RestoreRollbackCompletedError):
        backup.restore_archive(archive, state)
    assert texts(open_record("s", root=root)) == ["first", "only in the journal"]
    assert not (root / "z" / "record.sqlite").exists()


def test_many_files_need_no_lock_each_and_few_flushes_of_the_journal(state, tmp_path, monkeypatch):
    """Limits: one flush for 256 noted files, no lock file beside a member of a conversation, and no more open files."""
    record = open_record("s", create=True, root=state / "conversations")
    node = user(record, "a", "a")
    undo = Path(record.folder) / "file-undo" / "blobs"
    undo.mkdir(parents=True)
    for number in range(600):
        (undo / f"{number:064x}").write_bytes(b"%d" % number)
    kept = [record.files.keep(b"file %d" % number) for number in range(300)]
    with record.write(False) as w:
        for one in kept:
            w.file(node, one)
    archive = backup.create_backup()
    flushes, most = [], [0]
    real_flush, real_publish = backup._RestoreJournal._flush, backup._publish_restored

    def publish(*args, **kwargs):
        most[0] = max(most[0], len(os.listdir("/dev/fd")) if os.path.isdir("/dev/fd") else 0)
        real_publish(*args, **kwargs)

    monkeypatch.setattr(backup._RestoreJournal, "_flush", lambda self, **how: flushes.append(1) or real_flush(self, **how))
    monkeypatch.setattr(backup, "_publish_restored", publish)
    before = len(os.listdir("/dev/fd")) if os.path.isdir("/dev/fd") else 0
    there = _restored(archive, tmp_path / "restored")
    assert len(flushes) <= 2 + 902 // 256 + 1
    assert most[0] <= before + 30
    folder = there / "conversations" / "s"
    assert len(list((folder / "file-undo/blobs").iterdir())) == 600 and len(list((folder / "files").iterdir())) == 300
    assert [path.name for path in folder.rglob("*.lock")] in ([], ["record.lock"])


def test_neither_direction_holds_a_conversation_in_memory(state, tmp_path):
    """Limit: 8 MB for a record of 40 MB with a file of 40 MB, which nothing can pack."""
    record = open_record("s", create=True, root=state / "conversations")
    node = user(record, "a", "a")
    big = tmp_path / "big.bin"
    big.write_bytes(os.urandom(40_000_000))
    kept = record.files.keep(big, name="big.bin")
    with record.write(False) as w:
        w.file(node, kept)
        w.put("x.test", "large", os.urandom(20_000_000).hex())
    close_all()
    tracemalloc.start()
    try:
        archive = backup.create_backup()
        made = tracemalloc.get_traced_memory()[1]
        tracemalloc.reset_peak()
        _restored(archive, tmp_path / "restored")
        restored = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert max(made, restored) < 8_000_000, (made, restored)


def test_a_file_that_goes_while_it_is_archived_is_left_out(state, monkeypatch):
    """A writer replaces state files all the time; that ended the whole backup."""
    (state / "memory").mkdir()
    for name in ("a.md", "b.md", "c.md"):
        (state / "memory" / name).write_text(name)
    real = tarfile.TarFile.gettarinfo

    def gettarinfo(self, name=None, arcname=None, fileobj=None):
        if arcname == "memory/b.md":
            Path(name).unlink(missing_ok=True)
        return real(self, name, arcname, fileobj)

    monkeypatch.setattr(tarfile.TarFile, "gettarinfo", gettarinfo)
    with tarfile.open(backup.create_backup()) as tar:
        names = tar.getnames()
    assert {"memory/a.md", "memory/c.md"} <= set(names) and "memory/b.md" not in names


def test_a_checkpoint_brings_back_the_record_and_the_files_it_names(state):
    root = state / "conversations"
    record = open_record("s", create=True, root=root)
    node = user(record, "a", "first")
    with record.write() as w:
        stored = w.file(node, b"attached", name="n.txt")
    made = backup.create_pitr_checkpoint()
    assert list(made["databases"]) == ["conversations/s/record.sqlite"]
    assert purge(record, ["a"]) and not record.files.path(stored).exists()
    close_all()
    _killed_with_a_journal(root / "s", "b")
    assert backup.restore_pitr_checkpoint(str(made["checkpoint_id"])) == ["conversations/s/record.sqlite"]
    again = open_record("s", root=root)
    assert texts(again) == ["first"] and again.files.read(stored) == b"attached"


def test_an_archive_is_refused_before_anything_changes(state, tmp_path):
    """Members are checked as they are read; nothing is published before the last one."""
    record = open_record("s", create=True, root=state / "conversations")
    user(record, "a", "first")
    close_all()
    bad = tmp_path / "bad.tar.gz"
    with tarfile.open(bad, "w:gz") as tar:
        for name, content in (("backup-manifest.json", json.dumps({"format_version": 1, "credential_opt_in": False}).encode()),
                              ("conversations/s/record.sqlite", b"other"), ("../outside", b"x")):
            info = tarfile.TarInfo(name)
            info.size = len(content)
            tar.addfile(info, io.BytesIO(content))
    with pytest.raises(tarfile.TarError):
        backup.restore_archive(bad, state)
    assert texts(open_record("s", root=state / "conversations")) == ["first"]
    assert not list(tmp_path.glob(".restore-staging-*"))


def test_a_deleted_conversation_comes_back_with_its_files(state):
    from openprogram.state.store.session.files import held
    from openprogram.state.store.session.session_store import SessionStore

    store = SessionStore(state / "projects")
    store.create_session("s", "main", title="Kept")
    path = held.hold(store._session_dir("s"), b"attached", name="n.txt", attached=True)
    store.append_message("s", {"id": "u1", "role": "user", "content": f"see {path}"})
    archive = backup.create_backup()
    store.delete_session("s")
    assert store.get_messages("s") == [] and store.listed_session("s") is None
    store.close()
    close_all()
    backup.restore_archive(archive, state)
    store = SessionStore(state / "projects")
    assert store.listed_session("s")["title"] == "Kept"
    assert [row["content"] for row in store.get_messages("s")] == [f"see {path}"]
    assert Path(path).read_bytes() == b"attached"
    store.append_message("s", {"id": "u2", "role": "user", "content": "again", "predecessor": "u1"})
    assert len(store.get_messages("s")) == 2
    store.close()
