"""Unit tests for openprogram.state.store.snapshot.checkpoint.

Covers the lifecycle: back up a file pre-edit, mutate the file,
restore the turn, file is back to pre-edit content. Also exercises
the create-and-restore-removes path (agent creates a new file →
revert deletes it) and the idempotency guarantee (calling
checkpoint twice in the same turn doesn't double-back).
"""
from __future__ import annotations

from pathlib import Path

import pytest

from openprogram.state.store.snapshot.checkpoint import CheckpointStore
from openprogram.state.store.snapshot.checkpoint import store as checkpoint_store
from openprogram.state.store.snapshot.checkpoint.manifest import load
from openprogram.state.store.snapshot.checkpoint.paths import turn_manifest_path


@pytest.fixture
def session_dir(tmp_path: Path) -> Path:
    d = tmp_path / "session"
    d.mkdir()
    return d


@pytest.fixture
def workdir(tmp_path: Path) -> Path:
    d = tmp_path / "workdir"
    d.mkdir()
    return d


def test_backup_then_restore_existing_file(session_dir, workdir):
    """Pre-existing file: backup captures the original; restoring
    brings it back even after the agent overwrote it."""
    target = workdir / "foo.py"
    target.write_text("original content")

    store = CheckpointStore(session_dir)
    store.backup_before_edit("turn1", str(target))

    target.write_text("agent's new content")
    assert target.read_text() == "agent's new content"

    restored = store.restore_turn("turn1")
    assert str(target) in restored
    assert target.read_text() == "original content"


def test_create_then_restore_removes_file(session_dir, workdir):
    """File that didn't exist pre-turn: backup records that, and
    restoring deletes the freshly-created file."""
    target = workdir / "new.py"
    assert not target.exists()

    store = CheckpointStore(session_dir)
    store.backup_before_edit("turn1", str(target))

    target.write_text("agent's brand new file")
    assert target.exists()

    store.restore_turn("turn1")
    assert not target.exists()


def test_a_read_only_file_is_restored_and_removed(session_dir, workdir):
    changed, new = workdir / "changed.txt", workdir / "new.txt"
    changed.write_text("before")
    store = CheckpointStore(session_dir)
    for target in (changed, new):
        store.backup_before_edit("turn1", str(target))
    changed.write_text("after")
    new.write_text("after")
    for target in (changed, new):
        target.chmod(0o444)
    try:
        assert sorted(store.restore_turn("turn1")) == sorted([str(changed), str(new)])
        assert changed.read_text() == "before" and [p.name for p in workdir.iterdir()] == ["changed.txt"]
    finally:
        for target in workdir.iterdir():
            target.chmod(0o644)


def test_idempotent_within_turn(session_dir, workdir):
    """Calling checkpoint twice in the same turn for the
    same file: only the first backup wins (we want pre-turn state,
    not pre-second-edit state)."""
    target = workdir / "foo.py"
    target.write_text("V0")

    store = CheckpointStore(session_dir)
    store.backup_before_edit("turn1", str(target))

    target.write_text("V1")
    # Second call should be a no-op.
    store.backup_before_edit("turn1", str(target))

    target.write_text("V2")
    store.restore_turn("turn1")
    assert target.read_text() == "V0"


def test_independent_turns_isolated(session_dir, workdir):
    """Two turns each backup the same path. Restoring turn1 brings
    back V0 (turn1's pre-state). Restoring turn2 brings back V1
    (turn2's pre-state)."""
    target = workdir / "foo.py"
    target.write_text("V0")

    store = CheckpointStore(session_dir)
    store.backup_before_edit("turn1", str(target))
    target.write_text("V1")

    store.backup_before_edit("turn2", str(target))
    target.write_text("V2")

    store.restore_turn("turn2")
    assert target.read_text() == "V1"

    store.restore_turn("turn1")
    assert target.read_text() == "V0"


def test_manifest_records_pre_existing_flag(session_dir, workdir):
    """The manifest carries enough info that an external tool / UI
    can distinguish "agent edited an existing file" from "agent
    created a new file"."""
    existing = workdir / "old.py"
    existing.write_text("had this")
    fresh = workdir / "new.py"

    store = CheckpointStore(session_dir)
    store.backup_before_edit("turn1", str(existing))
    store.backup_before_edit("turn1", str(fresh))

    man = load(turn_manifest_path(session_dir, "turn1"))
    paths = {e["path"]: e["pre_existing"] for _, e in man["files"].items()}
    assert paths[str(existing)] is True
    assert paths[str(fresh)] is False


@pytest.mark.parametrize("before, after, added, removed", [
    pytest.param(b"one\ntwo\n", b"one\r\ntwo\r\n", 2, 2, id="LF made CRLF"),
    pytest.param(b"one\ntwo\n", b"one\ntwo", 1, 1, id="the newline at the end removed"),
    pytest.param(b"a\x0cb\n", b"A\x0cB\n", 1, 1, id="a form feed inside a line"),
])
def test_counts_are_of_the_lines_the_review_pane_shows(session_dir, workdir, before, after, added, removed):
    target = workdir / "notes.txt"
    target.write_bytes(before)
    store = CheckpointStore(session_dir)
    store.backup_before_edit("turn1", str(target))
    target.write_bytes(after)
    store.commit_after_edit("turn1", str(target), operation="edit")
    (row,) = store.list_file_history("turn1")
    assert row["stats"] == {"added": added, "removed": removed, "binary": False}


def test_list_backed_paths(session_dir, workdir):
    """list_backed_paths surfaces what the turn touched, useful for
    UI 'this turn edited N files' display."""
    a = workdir / "a.py"
    b = workdir / "b.py"
    a.write_text("a")
    b.write_text("b")

    store = CheckpointStore(session_dir)
    store.backup_before_edit("turn1", str(a))
    store.backup_before_edit("turn1", str(b))

    paths = store.list_backed_paths("turn1")
    assert set(paths) == {str(a), str(b)}


def test_recovery_data_is_outside_session_git_tree(session_dir, workdir):
    target = workdir / "outside.py"
    target.write_text("before", encoding="utf-8")
    store = CheckpointStore(session_dir)
    store.backup_before_edit("turn1", str(target))
    target.write_text("after", encoding="utf-8")
    store.commit_after_edit("turn1", str(target), operation="edit")

    assert not (session_dir / "file_backups").exists()
    recovery = session_dir.parent / ".file-recovery" / session_dir.name / "turn1"
    assert (recovery / "manifest.json").is_file()


def test_restore_missing_backup_is_skipped(session_dir, workdir):
    """If a backup blob was lost (user deleted it manually), restore
    skips that entry rather than crashing the whole revert."""
    a = workdir / "a.py"
    a.write_text("orig")
    store = CheckpointStore(session_dir)
    store.backup_before_edit("turn1", str(a))

    # User nukes the backup dir contents but leaves manifest.
    from openprogram.state.store.snapshot.checkpoint.paths import turn_backup_dir
    bd = turn_backup_dir(session_dir, "turn1")
    for p in bd.iterdir():
        if p.name != "manifest.json":
            p.unlink()

    a.write_text("modified")
    restored = store.restore_turn("turn1")
    assert restored == []
    assert a.read_text() == "modified"

def test_mutation_sequence_allocates_durable_increasing_values():
    """Each call hands out the next workspace-wide mutation order value,
    and the counter is durable: a later call (simulating another
    process) continues the sequence instead of restarting it.

    Regression guard for the allocation path itself: it must work on
    every platform — the file lock goes through ``openprogram.host._platform.locking``
    and the post-replace directory fsync is best-effort (Windows has no
    directory descriptor to sync; a hard failure there used to be
    possible).
    """
    first = CheckpointStore._next_mutation_sequence()
    second = CheckpointStore._next_mutation_sequence()
    assert second == first + 1

    third = CheckpointStore._next_mutation_sequence()
    assert third == second + 1


def test_history_apply_without_dir_fd_reverts_and_reapplies(
    session_dir, workdir, monkeypatch,
):
    monkeypatch.setattr(checkpoint_store, "_DIR_FD_APPLY_SUPPORTED", False)
    monkeypatch.setattr(
        "openprogram.state.paths.get_state_dir", lambda: workdir / "state",
    )
    target = workdir / "fallback.py"
    target.write_text("before", encoding="utf-8")
    store = CheckpointStore(session_dir)
    store.backup_before_edit("turn1", str(target))
    target.write_text("after", encoding="utf-8")
    store.commit_after_edit("turn1", str(target), operation="edit")

    reverted = store.apply_history_operation(
        "turn1", "revert", idempotency_key="fallback-revert",
    )
    assert reverted["status"] == "committed"
    assert target.read_text(encoding="utf-8") == "before"

    reapplied = store.apply_history_operation(
        "turn1", "reapply", idempotency_key="fallback-reapply",
    )
    assert reapplied["status"] == "committed"
    assert target.read_text(encoding="utf-8") == "after"


def test_snapshot_accepts_stable_descriptor_metadata_representation(
        session_dir, workdir, monkeypatch):
    import stat
    from types import SimpleNamespace

    target = workdir / "portable.py"
    target.write_text("original")
    observed = target.stat()
    original_fstat = checkpoint_store.os.fstat

    def descriptor_stat(fd):
        info = original_fstat(fd)
        if (info.st_dev, info.st_ino) == (observed.st_dev, observed.st_ino):
            fields = {name: getattr(info, name) for name in dir(info)
                      if name.startswith("st_")}
            fields["st_mode"] ^= stat.S_IXUSR
            return SimpleNamespace(**fields)
        return info

    monkeypatch.setattr(checkpoint_store.os, "fstat", descriptor_stat)
    store = CheckpointStore(session_dir)
    store.backup_before_edit("portable", str(target))
    target.write_text("changed")
    store.restore_turn("portable")
    assert target.read_text() == "original"
    assert stat.S_IMODE(target.stat().st_mode) == stat.S_IMODE(observed.st_mode)


@pytest.mark.parametrize("changed_api", ["descriptor", "path"])
def test_snapshot_rejects_metadata_change_during_read(
        session_dir, workdir, monkeypatch, changed_api):
    from types import SimpleNamespace

    target = workdir / "changing.py"
    target.write_text("original")
    observed = target.stat()
    original_fstat = checkpoint_store.os.fstat
    original_lstat = checkpoint_store.os.lstat
    reads = 0

    def changed(info):
        fields = {name: getattr(info, name) for name in dir(info)
                  if name.startswith("st_")}
        fields["st_mtime_ns"] += 1
        return SimpleNamespace(**fields)

    def descriptor_stat(fd):
        nonlocal reads
        info = original_fstat(fd)
        if (info.st_dev, info.st_ino) == (observed.st_dev, observed.st_ino):
            reads += 1
            if changed_api == "descriptor" and reads >= 2:
                return changed(info)
        return info

    def path_stat(path, *args, **kwargs):
        info = original_lstat(path, *args, **kwargs)
        if changed_api == "path" and reads >= 2 and Path(path) == target:
            return changed(info)
        return info

    monkeypatch.setattr(checkpoint_store.os, "fstat", descriptor_stat)
    monkeypatch.setattr(checkpoint_store.os, "lstat", path_stat)
    store = CheckpointStore(session_dir)
    with pytest.raises(checkpoint_store.MutationJournalError, match="changed while reading"):
        store.backup_before_edit("changing", str(target))
    assert target.read_text() == "original"
    assert store.restore_turn("changing") == []


def test_a_restore_that_cannot_replace_the_file_keeps_it(tmp_path, monkeypatch):
    target = tmp_path / "work.txt"
    target.write_text("before")
    store = CheckpointStore(tmp_path / "session")
    store.backup_before_edit("turn1", str(target))
    target.write_text("after")
    target.chmod(0o444)
    with monkeypatch.context() as patched:
        patched.setattr(checkpoint_store, "replace_file", lambda *_names: (_ for _ in ()).throw(PermissionError("held")))
        assert store.restore_turn("turn1") == []
    assert target.read_text() == "after" and [p.name for p in tmp_path.glob("work.txt*")] == ["work.txt"]
    assert store.restore_turn("turn1") == [str(target)]
    assert target.read_text() == "before"
