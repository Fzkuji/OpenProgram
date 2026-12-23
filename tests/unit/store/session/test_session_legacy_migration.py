"""Recoverable legacy migration: journal, external recovery, restart, delete."""
from __future__ import annotations

import os
from pathlib import Path

import pytest

from openprogram.state.store.project import project_store as projects
from openprogram.state.store.session.files.migration import (
    collect_legacy_candidates,
    load_journal,
    migrate_session,
    run_project_migration,
    run_startup_migration,
    staging_dir,
    update_journal_row,
)
from openprogram.state.store.session.files import migration
from openprogram.state.store.session.files.placement import (
    delete_intent_path,
    is_deleted,
    nested_session_dir,
    record_delete_intent,
)
from openprogram.state.store.session.files.session_log import SessionLog
from openprogram.state.store.session.session_store import SessionStore
from openprogram.state.store.session.session_store import SessionPlacementError


def _isolate(tmp_path: Path, monkeypatch) -> SessionStore:
    state = tmp_path / "state"
    state.mkdir()
    monkeypatch.setattr("openprogram.state.paths.get_state_dir", lambda: state)
    store = SessionStore(state / "sessions")
    monkeypatch.setattr(
        "openprogram.state.store.session.session_store.default_store", lambda: store)
    return store


def _legacy_session(tmp_path: Path, store: SessionStore, name: str = "paper"):
    workdir = tmp_path / name
    workdir.mkdir()
    proj = projects.resolve_project(workdir)
    sid = "legacy1"
    source = workdir / ".openprogram" / "sessions" / sid
    source.mkdir(parents=True)
    log = SessionLog(source)
    log.write_meta({"id": sid, "title": "kept", "project_id": proj.id})
    log.write_history(1, "user", "u1", {"id": "u1", "role": "user", "content": "hello"})
    recovery = source.parent / ".file-recovery" / sid
    recovery.mkdir(parents=True)
    (recovery / "turn1").mkdir()
    (recovery / "turn1" / "blob").write_text("before", encoding="utf-8")
    (source / "file_backups" / "old").mkdir(parents=True)
    (source / "file_backups" / "old" / "x").write_text("internal", encoding="utf-8")
    store._record_location(sid, source)
    projects.bind_session(sid, proj.id)
    store._index[sid] = {"id": sid, "title": "kept"}
    return proj, sid, source, recovery


def test_session_placement_lookup_failure_does_not_fallback_to_default(
    tmp_path, monkeypatch,
):
    # This assertion covers the managed/default placement contract. An
    # explicitly rooted standalone store intentionally has no project
    # registry to consult.
    state = tmp_path / "state"
    state.mkdir()
    monkeypatch.setattr("openprogram.state.paths.get_state_dir", lambda: state)
    store = SessionStore()

    def fail_lookup(_session_id):
        raise RuntimeError("registry unavailable")

    monkeypatch.setattr(projects, "project_for_session", fail_lookup)
    with pytest.raises(SessionPlacementError):
        store._session_dir("unresolved")


def test_fresh_explicit_store_prefers_nested_session_over_stale_location(
    tmp_path, monkeypatch,
):
    store = _isolate(tmp_path, monkeypatch)
    workdir = tmp_path / "project"
    workdir.mkdir()
    store.create_session("nested1", "main", project_path=str(workdir))
    project = projects.project_for_session("nested1")
    nested = nested_session_dir(store.root_path, project.id, "nested1")
    stale = tmp_path / "gone" / "nested1"
    store._record_location("nested1", stale)

    fresh = SessionStore(store.root_path)
    assert fresh._session_dir("nested1") == nested


def test_repeating_legacy_candidate_preserves_completed_migration(tmp_path, monkeypatch):
    store = _isolate(tmp_path, monkeypatch)
    _project, sid, source, _recovery = _legacy_session(tmp_path, store)
    entry = collect_legacy_candidates(store)[0]

    assert run_startup_migration(store)[sid] == "done"
    stale = dict(entry)
    stale["source_unavailable"] = True
    assert migrate_session(store, stale) == "done"
    assert not source.exists()
    assert load_journal(store.root_path)["sessions"][sid]["stage"] == "done"


def test_migration_publishes_session_and_external_recovery(tmp_path, monkeypatch):
    store = _isolate(tmp_path, monkeypatch)
    proj, sid, source, recovery = _legacy_session(tmp_path, store)
    result = run_startup_migration(store)
    assert result[sid] == "done"
    dest = nested_session_dir(store.root_path, proj.id, sid)
    assert (dest / "main.jsonl").read_text(encoding="utf-8")
    external = dest.parent / ".file-recovery" / sid
    assert (external / "turn1" / "blob").read_text(encoding="utf-8") == "before"
    assert not source.exists()
    assert not recovery.exists()
    assert SessionLog(dest).read_meta()["title"] == "kept"


def _link_to_folder(target: Path, link: Path) -> None:
    """A link as npm makes one for a package of a workspace: a junction on Windows, else a relative symbolic link."""
    if os.name == "nt":
        import _winapi

        _winapi.CreateJunction(str(target), str(link))
    else:
        link.symlink_to(os.path.relpath(target, link.parent), target_is_directory=True)


@pytest.mark.parametrize("interrupted", [False, True])
def test_a_migrated_session_keeps_links_into_its_own_folder(tmp_path, monkeypatch, interrupted):
    store = _isolate(tmp_path, monkeypatch)
    proj, sid, source, recovery = _legacy_session(tmp_path, store)
    for folder in (source, recovery):
        (folder / "packages" / "a").mkdir(parents=True)
        (folder / "packages" / "a" / "index.js").write_text("a", encoding="utf-8")
        (folder / "node_modules").mkdir()
        _link_to_folder(folder / "packages" / "a", folder / "node_modules" / "a")
    entry = collect_legacy_candidates(store)[0]
    if interrupted:
        move, moved = migration.move_session_folder, []

        def move_the_session_only(*args, **options):
            if moved:
                raise OSError("no recovery folder")
            moved.append(args)
            return move(*args, **options)

        with monkeypatch.context() as patch:
            patch.setattr(migration, "move_session_folder", move_the_session_only)
            assert migrate_session(store, entry) == "failed"

    assert migrate_session(store, entry) == "done", load_journal(store.root_path)["sessions"][sid]["error"]
    dest = nested_session_dir(store.root_path, proj.id, sid)
    for folder in (dest, dest.parent / ".file-recovery" / sid):
        assert os.path.samefile(folder / "node_modules" / "a", folder / "packages" / "a")


def test_migration_keeps_source_when_staged_file_fsync_fails(tmp_path, monkeypatch):
    store = _isolate(tmp_path, monkeypatch)
    _project, sid, source, _recovery = _legacy_session(tmp_path, store)
    real_open = os.open
    real_close = os.close
    real_fsync = os.fsync
    staged_fds = set()

    def track_open(path, flags, *args, **kwargs):
        fd = real_open(path, flags, *args, **kwargs)
        if str(staging_dir(store.root_path, sid)) in str(path):
            staged_fds.add(fd)
        return fd

    def fail_staged_fsync(fd):
        if fd in staged_fds:
            raise OSError("injected staged fsync failure")
        return real_fsync(fd)

    def forget_closed_fd(fd):
        staged_fds.discard(fd)
        return real_close(fd)

    monkeypatch.setattr(migration.os, "open", track_open)
    monkeypatch.setattr(migration.os, "close", forget_closed_fd)
    monkeypatch.setattr(migration.os, "fsync", fail_staged_fsync)

    assert migrate_session(store, collect_legacy_candidates(store)[0]) == "failed"
    assert source.exists()
    assert not nested_session_dir(store.root_path, _project.id, sid).exists()
    assert load_journal(store.root_path)["sessions"][sid]["stage"] == "failed"


def test_migration_flushes_nested_files_without_following_symlinks(
    tmp_path, monkeypatch,
):
    store = _isolate(tmp_path, monkeypatch)
    project, sid, source, _recovery = _legacy_session(tmp_path, store)
    outside = tmp_path / "outside.txt"
    outside.write_text("do not open", encoding="utf-8")
    link = source / "file_backups" / "outside-link"
    try:
        link.symlink_to(outside)
    except OSError as exc:
        pytest.skip(f"symlinks unavailable: {exc}")

    real_open = os.open
    real_close = os.close
    real_fsync = os.fsync
    staged_fds = {}
    flushed_paths = []

    def track_open(path, flags, *args, **kwargs):
        fd = real_open(path, flags, *args, **kwargs)
        if str(staging_dir(store.root_path, sid)) in str(path):
            staged_fds[fd] = str(path)
        return fd

    def record_fsync(fd):
        if fd in staged_fds:
            flushed_paths.append(staged_fds[fd])
        return real_fsync(fd)

    def forget_closed_fd(fd):
        staged_fds.pop(fd, None)
        return real_close(fd)

    monkeypatch.setattr(migration.os, "open", track_open)
    monkeypatch.setattr(migration.os, "close", forget_closed_fd)
    monkeypatch.setattr(migration.os, "fsync", record_fsync)

    assert migrate_session(store, collect_legacy_candidates(store)[0]) == "done"
    flushed_paths = [Path(path).as_posix() for path in flushed_paths]
    staged = staging_dir(store.root_path, sid).as_posix()
    assert any(path.endswith("/session/main.jsonl") for path in flushed_paths)
    assert any(path.endswith("/session/file_backups/old/x") for path in flushed_paths)
    assert any(path.endswith(f"/{sid}.recovery/turn1/blob") for path in flushed_paths)
    if os.name != "nt":
        assert any(path.endswith("/session/file_backups/old") for path in flushed_paths)
        assert any(path.endswith("/session/file_backups") for path in flushed_paths)
        assert any(path.endswith(f"/{sid}.recovery/turn1") for path in flushed_paths)
    assert not any(path.endswith("/session/file_backups/outside-link") for path in flushed_paths)
    assert staged not in flushed_paths
    assert outside.read_text(encoding="utf-8") == "do not open"


@pytest.mark.skipif(os.name == "nt", reason="Windows has no directory file descriptors")
def test_migration_keeps_source_when_nested_directory_fsync_fails(tmp_path, monkeypatch):
    store = _isolate(tmp_path, monkeypatch)
    project, sid, source, _recovery = _legacy_session(tmp_path, store)
    real_open = os.open
    real_close = os.close
    real_fsync = os.fsync
    staged_fds = {}

    def track_open(path, flags, *args, **kwargs):
        fd = real_open(path, flags, *args, **kwargs)
        if str(staging_dir(store.root_path, sid)) in str(path):
            staged_fds[fd] = str(path)
        return fd

    def fail_nested_directory_fsync(fd):
        if staged_fds.get(fd, "").endswith("/session/file_backups"):
            raise OSError("injected nested directory fsync failure")
        return real_fsync(fd)

    def forget_closed_fd(fd):
        staged_fds.pop(fd, None)
        return real_close(fd)

    monkeypatch.setattr(migration.os, "open", track_open)
    monkeypatch.setattr(migration.os, "close", forget_closed_fd)
    monkeypatch.setattr(migration.os, "fsync", fail_nested_directory_fsync)

    assert migrate_session(store, collect_legacy_candidates(store)[0]) == "failed"
    assert source.exists()
    assert not nested_session_dir(store.root_path, project.id, sid).exists()


def test_unavailable_source_stays_pending_not_empty(tmp_path, monkeypatch):
    store = _isolate(tmp_path, monkeypatch)
    proj, sid, source, _recovery = _legacy_session(tmp_path, store)
    import shutil
    shutil.rmtree(source.parent)
    result = migrate_session(store, {
        "session_id": sid, "project_id": proj.id,
        "source": str(source), "source_unavailable": True,
    })
    assert result == "pending"
    dest = nested_session_dir(store.root_path, proj.id, sid)
    assert not dest.exists()
    row = load_journal(store.root_path)["sessions"][sid]
    assert row["stage"] == "pending"
    assert sid in (projects.get_project(proj.id).session_ids or [])


def test_a_stale_pending_row_settles_once_the_copy_is_in_place(tmp_path, monkeypatch):
    """The workdir copy was migrated and cleaned up, but the journal still
    waits on it: the published session ends the wait."""
    store = _isolate(tmp_path, monkeypatch)
    proj, sid, source, _recovery = _legacy_session(tmp_path, store)
    entry = collect_legacy_candidates(store)[0]
    assert run_startup_migration(store)[sid] == "done"
    stale = dict(entry, source_unavailable=True, stage="pending")
    update_journal_row(store.root_path, sid, stale)

    assert run_project_migration(proj.id, store) == {sid: "done"}
    assert load_journal(store.root_path)["sessions"][sid]["stage"] == "done"


def test_delete_intent_prevents_resurrection(tmp_path, monkeypatch):
    store = _isolate(tmp_path, monkeypatch)
    proj, sid, source, _recovery = _legacy_session(tmp_path, store)
    record_delete_intent(store.root_path, sid, {"session_id": sid})
    result = migrate_session(store, {
        "session_id": sid, "project_id": proj.id, "source": str(source),
    })
    assert result == "deleted"
    assert is_deleted(store.root_path, sid)
    assert not nested_session_dir(store.root_path, proj.id, sid).exists()
    assert delete_intent_path(store.root_path, sid).is_file()


def test_interrupted_copy_resumes_without_clobber(tmp_path, monkeypatch):
    store = _isolate(tmp_path, monkeypatch)
    proj, sid, source, _recovery = _legacy_session(tmp_path, store)
    dest = nested_session_dir(store.root_path, proj.id, sid)
    dest.mkdir(parents=True)
    SessionLog(dest).write_meta({"id": sid, "title": "other"})
    result = migrate_session(store, {
        "session_id": sid, "project_id": proj.id, "source": str(source),
    })
    assert result == "failed"
    assert SessionLog(dest).read_meta()["title"] == "other"
    assert source.exists()


def test_collect_skips_home_owned_sessions(tmp_path, monkeypatch):
    store = _isolate(tmp_path, monkeypatch)
    workdir = tmp_path / "paper"
    workdir.mkdir()
    store.create_session("s1", "main", project_path=str(workdir))
    assert collect_legacy_candidates(store) == []


def test_unrelated_existing_destination_is_preserved_on_conflict(tmp_path, monkeypatch):
    store = _isolate(tmp_path, monkeypatch)
    proj, sid, source, _recovery = _legacy_session(tmp_path, store)
    dest = nested_session_dir(store.root_path, proj.id, sid)
    dest.mkdir(parents=True)
    marker = dest / "unrelated.txt"
    marker.write_text("keep", encoding="utf-8")
    assert migrate_session(store, {
        "session_id": sid, "project_id": proj.id, "source": str(source),
    }) == "failed"
    assert marker.read_text(encoding="utf-8") == "keep"
    assert source.exists()


def test_migration_flush_uses_writable_handles_on_windows(tmp_path, monkeypatch):
    from types import SimpleNamespace

    store = _isolate(tmp_path, monkeypatch)
    project, sid, source, _recovery = _legacy_session(tmp_path, store)
    descriptors = {}

    def open_file(path, flags, *args, **kwargs):
        fd = os.open(path, flags, *args, **kwargs)
        descriptors[fd] = flags
        return fd

    def flush_file(fd):
        if not descriptors[fd] & os.O_RDWR:
            raise OSError("Windows file flush requires write access")
        return os.fsync(fd)

    def close_file(fd):
        descriptors.pop(fd, None)
        return os.close(fd)

    windows_os = SimpleNamespace(**vars(os))
    windows_os.name = "nt"
    windows_os.open = open_file
    windows_os.fsync = flush_file
    windows_os.close = close_file
    monkeypatch.setattr(migration, "os", windows_os)
    result = migrate_session(store, {
        "session_id": sid, "project_id": project.id, "source": str(source),
    })
    assert result == "done", load_journal(store.root_path)
    destination = nested_session_dir(store.root_path, project.id, sid)
    assert SessionLog(destination).read_meta()["title"] == "kept"
    assert not source.exists()
    assert not descriptors
