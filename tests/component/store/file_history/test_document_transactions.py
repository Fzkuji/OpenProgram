"""Shared durable transaction boundary for project document publication."""

import errno
import hashlib
import json
import os
import stat
from pathlib import Path

import pytest

from openprogram.state.store.snapshot.checkpoint import CheckpointStore


def test_publish_document_writes_and_replays_immutable_receipt(tmp_path: Path) -> None:
    target = tmp_path / "document.bin"
    source = tmp_path / "candidate.bin"
    target.write_bytes(b"before\0")
    source.write_bytes(b"after\xff")
    journal = CheckpointStore(recovery_root=tmp_path / "history")

    result = journal.publish_document(
        "0123456789abcdef0123456789abcdef", target, source,
        expected_revision="37d9c830e637e2c7878943723f87aa2057db902a960353334ab23a57990e72ee",
        fingerprint="request-fingerprint",
    )

    assert result["status"] == "committed"
    assert target.read_bytes() == b"after\xff"
    assert result["before"]["blob_ref"]
    assert result["after"]["blob_ref"]
    assert (tmp_path / "history" / "operations" / "0123456789abcdef0123456789abcdef" / "intent.json").is_file()
    replay = journal.publish_document(
        "0123456789abcdef0123456789abcdef", target, source, fingerprint="request-fingerprint",
    )
    assert replay["transaction_id"] == result["transaction_id"]


def test_publish_document_distinguishes_absent_from_empty_and_rejects_corrupt_intent(
    tmp_path: Path,
) -> None:
    target = tmp_path / "new.bin"
    source = tmp_path / "candidate.bin"
    source.write_bytes(b"value")
    journal = CheckpointStore(recovery_root=tmp_path / "history")
    with pytest.raises(Exception):
        journal.publish_document("0123456789abcdef0123456789abcdee", target, source, expected_revision="" * 64, fingerprint="f")
    assert journal.publish_document("0123456789abcdef0123456789abcdee", target, source, expected_revision="absent", fingerprint="f")["status"] == "committed"

    broken = tmp_path / "history" / "operations" / "eeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee"
    broken.mkdir(parents=True)
    (broken / "intent.json").write_text("{broken", encoding="utf-8")
    assert journal.read_document_operation("eeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee")["status"] == "recovery_required"


def test_publish_document_rejects_oversized_source_before_target_change(tmp_path: Path) -> None:
    target = tmp_path / "target.bin"
    source = tmp_path / "source.bin"
    target.write_bytes(b"original")
    with source.open("wb") as handle:
        handle.truncate(64 * 1024 * 1024 + 1)
    journal = CheckpointStore(recovery_root=tmp_path / "history")
    with pytest.raises(Exception):
        journal.publish_document("fedcba9876543210fedcba9876543210", target, source, fingerprint=json.dumps({"x": 1}))
    assert target.read_bytes() == b"original"


def test_publish_document_uses_seconds_for_mtime_baseline_and_receipt(tmp_path: Path) -> None:
    target = tmp_path / "target.bin"
    source = tmp_path / "source.bin"
    target.write_bytes(b"old")
    source.write_bytes(b"new")
    expected_mtime = target.stat().st_mtime
    journal = CheckpointStore(recovery_root=tmp_path / "history")
    result = journal.publish_document(
        "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa", target, source,
        expected_revision="cba06b5736faf67e54b07b561eae94395e774c517a7d910a54369e1263ccfbd4",
        expected_mtime=expected_mtime, fingerprint="mtime-check",
    )
    assert result["status"] == "committed"
    assert isinstance(result["mtime"], float)
    assert result["mtime"] == target.stat().st_mtime


def test_publish_document_preserves_existing_target_mode(tmp_path: Path) -> None:
    target = tmp_path / "private.bin"
    source = tmp_path / "source.bin"
    target.write_bytes(b"old")
    source.write_bytes(b"new")
    target.chmod(0o600)
    result = CheckpointStore(recovery_root=tmp_path / "history").publish_document(
        "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb", target, source,
        expected_revision="cba06b5736faf67e54b07b561eae94395e774c517a7d910a54369e1263ccfbd4",
        fingerprint="mode-check",
    )
    assert result["status"] == "committed"
    if os.name != "nt":  # Windows has the read-only bit alone
        assert stat.S_IMODE(target.stat().st_mode) == 0o600
        assert result["after"]["mode"] == "0600"


def test_read_document_operation_rejects_malformed_receipts_and_operation_mismatch(
    tmp_path: Path,
) -> None:
    history = tmp_path / "history"
    operation = "cccccccccccccccccccccccccccccccc"
    operation_dir = history / "operations" / operation
    operation_dir.mkdir(parents=True)
    (operation_dir / "intent.json").write_text(json.dumps({
        "status": "committed", "operation_id": "different",
        "transaction_id": "tx", "fingerprint": "fp", "before": {},
        "after": "not-a-descriptor",
    }), encoding="utf-8")
    result = CheckpointStore(recovery_root=history).read_document_operation(operation)
    assert result["status"] == "recovery_required"
    assert result["error_code"] == "RECOVERY_REQUIRED"


def test_read_document_operation_keeps_prepared_receipt_recovery_visible(tmp_path: Path) -> None:
    history = tmp_path / "history"
    operation = "dddddddddddddddddddddddddddddddd"
    operation_dir = history / "operations" / operation
    operation_dir.mkdir(parents=True)
    (operation_dir / "intent.json").write_text(json.dumps({
        "status": "prepared", "operation_id": operation,
        "transaction_id": "tx", "fingerprint": "fp", "before": {"kind": "absent"},
        "after": {"kind": "regular", "blob_ref": "candidate", "sha256": "a" * 64,
                  "mode": "0644", "size": 1},
    }), encoding="utf-8")
    result = CheckpointStore(recovery_root=history).read_document_operation(operation)
    assert result["status"] == "recovery_required"
    assert result["before"]["kind"] == "absent"


@pytest.fixture
def no_hard_links(monkeypatch):
    """A drive formatted exFAT or FAT32."""
    def refuse(*args, **kwargs):
        raise OSError(errno.EPERM, "the file system has no hard links")

    monkeypatch.setattr(os, "link", refuse)


def _names(folder: Path) -> list[str]:
    return sorted(path.name for path in folder.iterdir())


def test_a_document_is_saved_on_a_drive_without_hard_links(tmp_path: Path, no_hard_links) -> None:
    folder = tmp_path / "drive"
    folder.mkdir()
    target, source = folder / "notes.md", tmp_path / "candidate"
    target.write_bytes(b"before")
    source.write_bytes(b"after")
    journal = CheckpointStore(recovery_root=tmp_path / "history")
    assert journal.publish_document("a" * 32, target, source, fingerprint="f")["status"] == "committed"
    assert target.read_bytes() == b"after" and _names(folder) == ["notes.md"]
    created = folder / "new.md"
    assert journal.publish_document("b" * 32, created, source, fingerprint="f")["status"] == "committed"
    assert created.read_bytes() == b"after" and _names(folder) == ["new.md", "notes.md"]


def test_a_save_that_cannot_publish_puts_the_document_back(tmp_path: Path, monkeypatch) -> None:
    from openprogram.state.store.snapshot.checkpoint import store

    folder = tmp_path / "drive"
    folder.mkdir()
    target, source = folder / "notes.md", tmp_path / "candidate"
    target.write_bytes(b"before")
    source.write_bytes(b"after")
    publish, calls = store.publish_new_file, []

    def fail_once(*args, **kwargs):
        calls.append(args)
        if len(calls) == 1:
            raise OSError(errno.EIO, "the drive did not answer")
        publish(*args, **kwargs)

    monkeypatch.setattr(store, "publish_new_file", fail_once)
    result = CheckpointStore(recovery_root=tmp_path / "history").publish_document("a" * 32, target, source, fingerprint="f")
    assert result["status"] == "rolled_back"
    assert target.read_bytes() == b"before" and _names(folder) == ["notes.md"]


def test_a_document_left_moved_aside_comes_back_before_the_next_save(tmp_path: Path, monkeypatch) -> None:
    from openprogram.state.store.snapshot.checkpoint import store

    folder = tmp_path / "drive"
    folder.mkdir()
    target, source = folder / "notes.md", tmp_path / "candidate"
    target.write_bytes(b"before")
    source.write_bytes(b"after")
    journal = CheckpointStore(recovery_root=tmp_path / "history")

    def fail(*args, **kwargs):
        raise OSError(errno.EIO, "the drive did not answer")

    with monkeypatch.context() as broken:
        broken.setattr(store, "publish_new_file", fail)
        assert journal.publish_document("a" * 32, target, source, fingerprint="f")["status"] == "recovery_required"
    assert not target.exists()

    journal.put_back_document(target)
    assert target.read_bytes() == b"before" and _names(folder) == ["notes.md"]
    assert journal.publish_document("b" * 32, target, source, fingerprint="g")["status"] == "committed"

    target.unlink()
    journal.put_back_document(target)
    assert not target.exists(), "a document its owner deleted stays deleted"


def test_a_document_changed_while_it_was_moved_aside_comes_back(tmp_path: Path, monkeypatch) -> None:
    from openprogram.state.store.snapshot.checkpoint import store

    folder = tmp_path / "drive"
    folder.mkdir()
    target, source = folder / "notes.md", tmp_path / "candidate"
    target.write_bytes(b"before")
    source.write_bytes(b"after")
    journal = CheckpointStore(recovery_root=tmp_path / "history")

    def written_by_another_program(*args, **kwargs):
        for moved in folder.glob(".notes.md.*.guard"):
            moved.write_bytes(b"theirs")
        raise OSError(errno.EIO, "the drive did not answer")

    with monkeypatch.context() as broken:
        broken.setattr(store, "publish_new_file", written_by_another_program)
        assert journal.publish_document("a" * 32, target, source, fingerprint="f")["status"] == "recovery_required"
    assert not target.exists()
    journal.put_back_document(target)
    assert target.read_bytes() == b"theirs" and _names(folder) == ["notes.md"]


@pytest.mark.skipif(os.name != "nt", reason="only Windows refuses to rename an open file")
def test_a_document_changed_during_a_save_comes_back_through_a_sharing_violation(tmp_path: Path, monkeypatch) -> None:
    folder = tmp_path / "drive"
    folder.mkdir()
    target, source = folder / "notes.md", tmp_path / "candidate"
    target.write_bytes(b"before")
    source.write_bytes(b"after")
    rename, refused = os.rename, []

    def busy(old, new, **kwargs):
        if str(old).endswith(".guard") and not refused:
            refused.append(old)
            raise PermissionError(errno.EACCES, "in use by another process")
        rename(old, new, **kwargs)
        if str(new).endswith(".guard"):
            Path(new).write_bytes(b"theirs")

    monkeypatch.setattr(os, "rename", busy)
    result = CheckpointStore(recovery_root=tmp_path / "history").publish_document("a" * 32, target, source, fingerprint="f")
    assert refused and result["status"] != "committed"
    assert target.read_bytes() == b"theirs" and _names(folder) == ["notes.md"]


@pytest.fixture
def interrupted_save(tmp_path: Path, monkeypatch):
    """A project whose document an interrupted save left moved aside, and its history."""
    from types import SimpleNamespace

    from openprogram.state.store.document_history import DocumentHistory
    from openprogram.state.store.project import project_store
    from openprogram.state.store.snapshot.checkpoint import store

    project = tmp_path / "project"
    project.mkdir()
    (project / "note.md").write_bytes(b"first")
    monkeypatch.setattr(project_store, "get_project",
                        lambda project_id: SimpleNamespace(id=project_id, path=str(project), is_default=True))
    history = DocumentHistory(tmp_path / "home")

    class WorkerEnded(BaseException):
        pass

    def end(*args, **kwargs):
        raise WorkerEnded

    with monkeypatch.context() as broken:
        broken.setattr(store, "publish_new_file", end)
        with pytest.raises(WorkerEnded):
            history.publish("p1", "note.md", b"second", baseline_revision=hashlib.sha256(b"first").hexdigest())
    assert not (project / "note.md").exists()
    return project, history


def test_a_worker_start_brings_back_the_document_of_an_interrupted_save(interrupted_save, tmp_path: Path) -> None:
    from openprogram.state.store.document_history import DocumentHistory

    project, _ = interrupted_save
    assert DocumentHistory(tmp_path / "home").put_back_unfinished() == 1
    assert (project / "note.md").read_bytes() == b"first" and _names(project) == ["note.md"]
    (project / "note.md").unlink()
    assert DocumentHistory(tmp_path / "home").put_back_unfinished() == 0
    assert _names(project) == [], "a document its owner deleted stays deleted"
    assert DocumentHistory(tmp_path / "unused").put_back_unfinished() == 0
    assert not (tmp_path / "unused").exists()


def test_reading_a_document_brings_it_back_after_an_interrupted_save(interrupted_save, tmp_path: Path, monkeypatch) -> None:
    from openprogram.interfaces.server.routes.files import documents

    project, history = interrupted_save
    monkeypatch.setattr(documents, "DocumentHistory", _bound_to(tmp_path / "home"))
    assert documents._current_content("p1", "note.md").body == b"first"
    assert _names(project) == ["note.md"]


def _bound_to(root: Path):
    from openprogram.state.store.document_history import DocumentHistory

    class Bound(DocumentHistory):
        def __init__(self) -> None:
            super().__init__(root)

    return Bound


def test_saving_again_brings_back_a_document_an_unfinished_save_moved_aside(tmp_path: Path, monkeypatch) -> None:
    from types import SimpleNamespace

    from openprogram.state.store.document_history import DocumentHistory
    from openprogram.state.store.project import project_store
    from openprogram.state.store.snapshot.checkpoint import store

    project = tmp_path / "project"
    project.mkdir()
    (project / "note.md").write_bytes(b"first")
    monkeypatch.setattr(project_store, "get_project",
                        lambda project_id: SimpleNamespace(id=project_id, path=str(project), is_default=True))
    history = DocumentHistory(tmp_path / "home")
    baseline = hashlib.sha256(b"first").hexdigest()

    def fail(*args, **kwargs):
        raise OSError(errno.EIO, "the drive did not answer")

    with monkeypatch.context() as broken:
        broken.setattr(store, "publish_new_file", fail)
        assert history.publish("p1", "note.md", b"second", baseline_revision=baseline)["status"] == "recovery_required"
    assert not (project / "note.md").exists()
    assert history.publish("p1", "note.md", b"second", baseline_revision=baseline)["status"] == "committed"
    assert (project / "note.md").read_bytes() == b"second" and _names(project) == ["note.md"]
