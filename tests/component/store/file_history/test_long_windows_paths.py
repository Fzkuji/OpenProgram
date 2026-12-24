"""Recovery data opens on Windows where its own layout passes 260 characters.

Two digests, an operation id and a versioned blob name come to about 250
characters below the home folder, so an ordinary home already passed the limit
and every save of a document failed.
"""
from __future__ import annotations

import hashlib
import os
import sqlite3
from pathlib import Path
from types import SimpleNamespace

import pytest

from openprogram.host._platform import filesystem
from openprogram.state.store.document_history import DocumentHistory, DocumentHistoryError
from openprogram.state.store.project import project_store
from openprogram.state.store.snapshot.checkpoint import CheckpointStore
from openprogram.state.store.snapshot.checkpoint.paths import session_backup_root, turn_backup_dir

windows = pytest.mark.skipif(os.name != "nt", reason="Windows path limit")


def _deep(root: Path, length: int) -> Path:
    """A folder below ``root`` whose own path has at least ``length`` characters."""
    while len(str(root)) < length:
        root = root / "folder-name"
    root.mkdir(parents=True)
    return root


@windows
@pytest.mark.parametrize("path, spelled", [
    (r"C:\Users\someone\data", r"\\?\C:\Users\someone\data"),
    (r"C:\Users\someone\x\..\data", r"\\?\C:\Users\someone\data"),
    (r"\\server\share\data", r"\\?\UNC\server\share\data"),
    (r"\\?\C:\Users\someone\data", r"\\?\C:\Users\someone\data"),
])
def test_a_deep_directory_has_the_extended_prefix_once(path, spelled):
    assert str(filesystem.deep_directory(path)) == spelled
    assert str(filesystem.deep_directory(path) / "child") == spelled + r"\child"


@pytest.mark.skipif(os.name == "nt", reason="POSIX paths are unchanged")
def test_a_deep_directory_is_unchanged_on_posix():
    assert filesystem.deep_directory("/home/someone/data") == Path("/home/someone/data")
    assert filesystem.deep_directory("relative") == Path("relative")


def test_a_document_is_saved_read_back_and_restored_below_a_long_home(tmp_path, monkeypatch):
    project = tmp_path / "project"
    project.mkdir()
    (project / "note.md").write_bytes(b"first")
    monkeypatch.setattr(project_store, "get_project",
                        lambda project_id: SimpleNamespace(id=project_id, path=str(project), is_default=True))
    history = DocumentHistory(_deep(tmp_path / "home", 150))

    saved = history.publish("p1", "note.md", b"second", baseline_revision=hashlib.sha256(b"first").hexdigest())
    assert (project / "note.md").read_bytes() == b"second"
    blobs = [os.path.join(folder, name) for folder, _, names in os.walk(history._dir("p1", "note.md"))
             for name in names]
    assert max(len(path.removeprefix("\\\\?\\")) for path in blobs) > 260

    [entry, *_] = history.list("p1", "note.md")["entries"]
    version = entry["version_id"]
    assert saved["status"] == "committed"
    assert history.content("p1", "note.md", version, "after") == b"second"
    assert history.content("p1", "note.md", version, "before") == b"first"
    history.restore("p1", "note.md", version, side="before", baseline_revision=hashlib.sha256(b"second").hexdigest(),
                    idempotency_key="restore")
    assert (project / "note.md").read_bytes() == b"first"


def test_a_turns_edit_is_recorded_and_restored_below_a_long_session_folder(tmp_path):
    session = _deep(tmp_path / "sessions", 170) / "session-id"
    session.mkdir()
    target = tmp_path / "work.txt"
    target.write_text("before")
    store = CheckpointStore(session)
    store.backup_before_edit("turn-" + "1" * 32, str(target))
    target.write_text("after")
    assert store.restore_turn("turn-" + "1" * 32) == [str(target)]
    assert target.read_text() == "before"
    assert turn_backup_dir(session, "turn-" + "1" * 32).is_relative_to(session_backup_root(session))


@windows
def test_a_target_near_the_limit_is_replaced_through_its_longer_siblings(tmp_path):
    # The target itself fits in 260 characters; the temporary and guard names
    # beside it, about 60 characters longer, don't.
    folder = _deep(tmp_path / "project", 215)
    target = folder / "document.md"
    assert len(str(target)) < 248 < len(str(target)) + 40
    target.write_bytes(b"old")
    source = tmp_path / "candidate"
    source.write_bytes(b"new")
    journal = CheckpointStore(recovery_root=tmp_path / "history")
    done = journal.publish_document("0" * 32, target, source, fingerprint="f")
    assert done["status"] == "committed" and target.read_bytes() == b"new"
    assert os.listdir(folder) == ["document.md"]


#: Line ends, and a Ctrl-Z at the end, which a text-mode descriptor changes.
KEPT = b"kept\nline\r\n\x1a"


def _long_blob(root: Path) -> Path:
    """A file below ``root`` past 260 characters, as a save leaves one."""
    folder = filesystem.deep_directory(root / ("a" * 64) / ("b" * 64) / "operations" / ("c" * 32))
    folder.mkdir(parents=True)
    blob = folder / f"candidate.{'d' * 32}"
    blob.write_bytes(KEPT)
    return blob


def test_a_backup_holds_long_files_and_restores_them(tmp_path, monkeypatch):
    from openprogram.operations import backup

    state = _deep(tmp_path / "home", 100)
    monkeypatch.setattr(backup, "_state_dir", lambda: state)
    blob = _long_blob(state / "project-file-history")
    assert len(str(blob)) > 260
    (state / "config.json").write_text("{}")
    with sqlite3.connect(state / "usage.db") as database:
        database.execute("CREATE TABLE t (x)")
        database.executemany("INSERT INTO t VALUES (?)", [(n,) for n in range(3000)])
    database.close()
    archive = backup.create_backup()
    # over the file as it is now, then where it is missing
    blob.write_bytes(b"later")
    backup.restore_archive(archive, state)
    assert blob.read_bytes() == KEPT
    with sqlite3.connect(state / "usage.db") as database:
        assert database.execute("PRAGMA integrity_check").fetchone() == ("ok",)
        assert database.execute("SELECT count(*) FROM t").fetchone() == (3000,)
    database.close()
    filesystem.remove_tree(state / "project-file-history")
    assert not (state / "project-file-history").exists()
    backup.restore_archive(archive, state)
    assert blob.read_bytes() == KEPT


def test_a_restore_that_fails_puts_long_files_back(tmp_path, monkeypatch):
    from openprogram.operations import backup

    state = _deep(tmp_path / "home", 100)
    monkeypatch.setattr(backup, "_state_dir", lambda: state)
    blob = _long_blob(state / "project-file-history")
    archive = backup.create_backup()
    blob.write_bytes(b"later")
    monkeypatch.setattr(backup._RestoreJournal, "finish", lambda self: (_ for _ in ()).throw(OSError("stopped")))
    with pytest.raises(backup.RestoreRollbackCompletedError):
        backup.restore_archive(archive, state)
    assert blob.read_bytes() == b"later"


def test_deleting_a_conversation_removes_its_long_recovery_files(tmp_path):
    from openprogram.state.store import SessionStore

    store = SessionStore(root_path=_deep(tmp_path / "home", 120))
    store.create_session("s1", agent_id="main", title="t")
    root = session_backup_root(store._session_dir("s1"))
    blob = _long_blob(root)
    store.delete_session("s1")
    assert not blob.exists() and not root.exists()


def test_deleting_a_conversation_removes_long_files_in_its_working_folder(tmp_path):
    from openprogram.state.store import SessionStore

    store = SessionStore(root_path=tmp_path / "sessions")
    store.create_session("s1", agent_id="main", title="t")
    folder = store._session_dir("s1")
    blob = _long_blob(store.session_workdir("s1") / "node_modules")
    assert len(str(blob)) > 260
    store.delete_session("s1")
    assert not blob.exists() and not filesystem.deep_directory(folder).exists()


def test_a_document_with_a_long_path_of_its_own_is_saved_and_restored(tmp_path, monkeypatch):
    project = tmp_path / "project"
    relative = "/".join(["nested-folder"] * 20 + ["note.md"])
    target = filesystem.deep_directory(project).joinpath(*relative.split("/"))
    target.parent.mkdir(parents=True)
    target.write_bytes(b"first")
    monkeypatch.setattr(project_store, "get_project",
                        lambda project_id: SimpleNamespace(id=project_id, path=str(project), is_default=True))
    history = DocumentHistory(tmp_path / "history")
    revision = lambda raw: hashlib.sha256(raw).hexdigest()

    saved = history.publish("p1", relative, b"second", baseline_revision=revision(b"first"),
                            expected_mtime=target.stat().st_mtime)
    assert (saved["status"], target.read_bytes()) == ("committed", b"second")
    assert saved["mtime"] == target.stat().st_mtime
    with pytest.raises(DocumentHistoryError, match="baseline"):
        history.publish("p1", relative, b"third", baseline_revision=revision(b"first"))
    history.restore("p1", relative, saved["version_id"], side="before",
                    baseline_revision=revision(b"second"), idempotency_key="restore")
    assert target.read_bytes() == b"first"
    created = relative.replace("note.md", "new.md")
    assert history.publish("p1", created, b"new", baseline_revision="absent")["status"] == "committed"
    assert (target.parent / "new.md").read_bytes() == b"new"


def test_a_turns_edit_of_a_file_with_a_long_path_is_restored(tmp_path):
    folder = tmp_path / "work"
    while len(str(folder)) < 270:
        folder = folder / "nested-folder"
    native = filesystem.deep_directory(folder)
    native.mkdir(parents=True)
    (native / "a.txt").write_bytes(b"before")
    session = tmp_path / "sessions" / "s1"
    session.mkdir(parents=True)
    journal = CheckpointStore(session)
    journal.backup_before_edit("t1", str(folder / "a.txt"))
    (native / "a.txt").write_bytes(b"after")
    journal.commit_after_edit("t1", str(folder / "a.txt"), operation="edit", after=b"after")
    [row] = journal.list_mutations("t1")
    assert (row["operation"], row["before"]["kind"], row["after"]["kind"]) == ("modify", "regular", "regular")
    result = journal.apply_history_operation("t1", "revert", idempotency_key="key")
    assert result["status"] == "committed", result
    assert (native / "a.txt").read_bytes() == b"before"


def test_a_point_in_time_checkpoint_holds_conversations_whose_files_pass_260_characters_in_it(tmp_path):
    from openprogram.operations import backup
    from openprogram.state.store.record import close_all, open_record
    from tests.support.conversation_record import texts, user

    state = _deep(tmp_path / "home", 80)
    session_id = "i" * (245 - len(str(state / "conversations" / "files" / ("0" * 64))))     # fits in the state folder itself
    record = open_record(session_id, create=True, root=state / "conversations")
    user(record, "a", "first")
    with record.write() as w:
        stored = w.file(w.find("a"), KEPT)
    checkpoint = backup.create_pitr_checkpoint(state_dir=state)
    user(record, "b", "second")
    close_all()
    record.files.path(stored).unlink()
    assert backup.restore_pitr_checkpoint(checkpoint["checkpoint_id"], state_dir=state)
    again = open_record(session_id, root=state / "conversations")
    assert texts(again) == ["first"] and again.files.read(stored) == KEPT
    close_all()


def test_a_converted_conversation_takes_its_long_files_along(tmp_path):
    from openprogram.operations.convert_records import convert_some
    from tests.support.old_conversations import folder, unpack

    state = unpack(_deep(tmp_path / "home", 80), "helpers")
    old = folder(state, "helpers")
    _long_blob(old / "workdir" / "node_modules")
    _long_blob(old.parent / ".file-recovery" / "helpers" / "blobs")
    [converted] = convert_some(state).results
    assert (converted.state, converted.reason) == ("converted", "")
    now = filesystem.deep_directory(state / "conversations" / "helpers")
    for kept in (now / "work" / "node_modules", now / "file-undo" / "blobs"):
        [copied] = [path for path in kept.rglob("candidate.*")]
        assert copied.read_bytes() == KEPT and len(str(copied)) > 260


def test_an_attachment_with_a_long_path_is_named_as_a_file_of_its_conversation(tmp_path):
    """Else the message does not keep it, and a sweep removes it."""
    from openprogram.state.store.record import close_all, open_record
    from openprogram.state.store.session.files.held import hold

    record = open_record("s" * 60, create=True, root=_deep(tmp_path / "home", 150) / "conversations")
    path = hold(record.folder, KEPT, name="a.txt", attached=True)
    assert len(str(path)) > 260 and path == Path(record.files.folder, path.name)
    _text, [named] = record.files.portable(str(path), attached=True)
    assert named.stored == path.name and not _text.startswith("\\\\?\\")
    assert hold(record.folder, KEPT, name="a.txt", attached=True) == path
    close_all()
