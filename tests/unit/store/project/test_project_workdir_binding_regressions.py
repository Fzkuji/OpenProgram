"""Targeted regressions for project/session/workdir binding, normalization, and races."""
from __future__ import annotations

import os
from pathlib import Path
import shutil

import pytest

from openprogram.runtime.context.session_database import SessionDB
from openprogram.runtime.conversation.session_settings import workdir as _workdir
from openprogram.state.store.project import location as project_location
from openprogram.state.store.project import project_store as projects
from openprogram.state.store.session.session_store import SessionStore
from tests.support.conversations import put_in_project


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    state = tmp_path / "state"
    state.mkdir()
    monkeypatch.setattr("openprogram.state.paths.get_state_dir", lambda: state)
    db = SessionDB(state / "projects")
    monkeypatch.setattr("openprogram.runtime.context.session_database.default_db", lambda: db)
    monkeypatch.setattr("openprogram.state.store.session.session_store.default_store", lambda: db)
    return db


def _mkdir_project(tmp_path: Path, name: str):
    folder = tmp_path / name
    folder.mkdir(parents=True, exist_ok=True)
    return projects.resolve_project(folder, name=name)


def test_a_session_has_one_project_and_keeps_it_when_another_is_unknown(env, tmp_path: Path):
    a = _mkdir_project(tmp_path, "a")
    b = _mkdir_project(tmp_path, "b")

    put_in_project("s1", a.id)
    put_in_project("s1", b.id)

    assert projects.conversation_ids(a.id) == []
    assert projects.conversation_ids(b.id) == ["s1"]
    assert projects.project_for_session("s1").id == b.id

    # An unknown target must not take the session out of its current project.
    for change in (env.move_session, env.assign_project):
        with pytest.raises(ValueError):
            change("s1", "does-not-exist")
    assert projects.conversation_ids(b.id) == ["s1"]
    assert projects.project_for_session("s1").id == b.id


def test_resolve_project_relative_dot_uses_resolved_name_and_home_returns_default(
    env, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
):
    fake_home = tmp_path / "home_dir"
    fake_home.mkdir()
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))

    home_proj = projects.resolve_project(fake_home)
    assert home_proj.is_default is True
    assert not (fake_home / ".openprogram" / "project.json").exists()

    work = tmp_path / "named-repo"
    work.mkdir()
    monkeypatch.chdir(work)
    dot_proj = projects.resolve_project(".")
    assert dot_proj.name == "named-repo"
    assert Path(dot_proj.path) == work.resolve()


@pytest.mark.skipif(os.name == "nt", reason="POSIX directory symlink regression")
def test_reattach_enclosing_and_sibling_follow_work_with_symlinks_and_relative_paths(
    env, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
):
    old_group = tmp_path / "old-group"
    p1_old = old_group / "one"
    p2_old = old_group / "two"
    (p1_old / "sub").mkdir(parents=True)
    p2_old.mkdir(parents=True)

    p1 = projects.resolve_project(p1_old)
    p2 = projects.resolve_project(p2_old)

    new_group = tmp_path / "new-group"
    old_group.rename(new_group)
    link_parent = tmp_path / "link-group"
    link_parent.symlink_to(new_group, target_is_directory=True)

    # Relocate p1 via symlinked path; sibling p2 should still match and follow.
    projects.relocate_project(p1.id, link_parent / "one", replace_identity=True)
    assert Path(projects.get_project(p2.id).path) == (new_group / "two").resolve()

    # Move p1 again and open a subfolder via relative path -> enclosing project reattaches.
    moved_again = tmp_path / "moved-one"
    (new_group / "one").rename(moved_again)
    monkeypatch.chdir(moved_again)
    projects.resolve_project("sub")
    assert Path(projects.get_project(p1.id).path) == moved_again.resolve()


def test_legacy_identity_upgrade_preserves_a_concurrent_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
):
    from openprogram.state.store.project import identity

    state = tmp_path / "state"
    state.mkdir()
    monkeypatch.setattr("openprogram.state.paths.get_state_dir", lambda: state)
    folder = tmp_path / "legacy"
    folder.mkdir()
    proj = projects.resolve_project(folder)
    (folder / ".openprogram" / "project.json").unlink()
    proj.directory_identity = identity.inode_token(folder)
    projects._upsert(proj)

    real_matches = identity.captured_identity_matches

    def matches_after_concurrent_change(project, path):
        ok = real_matches(project, path)
        projects.update_project(proj.id, {"name": "Changed meanwhile"})
        return ok

    monkeypatch.setattr(identity, "captured_identity_matches", matches_after_concurrent_change)
    assert project_location.refresh_project_location(proj.id) == project_location.AVAILABLE
    updated = projects.get_project(proj.id)
    assert updated.directory_identity.startswith("marker:")
    assert updated.name == "Changed meanwhile"


def test_create_session_existing_and_deleted_and_explicit_project_id_precedence(
    env: SessionStore, tmp_path: Path,
):
    a = _mkdir_project(tmp_path, "a")
    b = _mkdir_project(tmp_path, "b")
    other_dir = tmp_path / "other"
    other_dir.mkdir()

    # Explicit non-default project_id takes precedence over work_dir fallback.
    env.create_session("s1", "main", project_id=a.id, work_dir=str(other_dir))
    assert projects.project_for_session("s1").id == a.id
    assert env.get_session("s1")["project_id"] == a.id

    # Re-calling create_session on already-created session keeps its project.
    env.create_session("s1", "main", project_id=b.id)
    assert projects.project_for_session("s1").id == a.id
    assert env.get_session("s1")["project_id"] == a.id

    # Deleted session cannot be resurrected by create_session.
    env.delete_session("s1")
    env.create_session("s1", "main", project_id=b.id)
    assert projects.project_for_session("s1") is None
    assert env.get_session("s1") is None


def test_create_session_blocked_missing_project_leaves_nothing(
    env: SessionStore, tmp_path: Path,
):
    gone = tmp_path / "gone"
    gone.mkdir()
    proj = projects.resolve_project(gone, name="gone")
    shutil.rmtree(gone)

    env.create_session("s-blocked", "main", project_id=proj.id)
    assert env.get_session("s-blocked") is None and env.list_sessions() == []
    assert projects.project_for_session("s-blocked") is None


def test_assign_project_enforces_freeze_rejects_deleted_and_moves_draft(
    env: SessionStore, tmp_path: Path,
):
    a = _mkdir_project(tmp_path, "a")
    b = _mkdir_project(tmp_path, "b")

    # 0-turn session moves cleanly between projects and back to default.
    env.create_session("draft", "main", project_id=a.id)
    env.assign_project("draft", b.id)
    assert env.get_session("draft")["project_id"] == b.id
    assert projects.project_for_session("draft").id == b.id

    env.assign_project("draft", projects.DEFAULT_PROJECT_ID)
    assert env.get_session("draft")["project_id"] == projects.DEFAULT_PROJECT_ID
    assert projects.project_for_session("draft").id == projects.DEFAULT_PROJECT_ID

    # Once a session has turns, assign_project refuses switching to another project.
    env.append_message("draft", {"id": "u1", "role": "user", "content": "hi", "predecessor": None})
    with pytest.raises(ValueError, match="frozen"):
        env.assign_project("draft", a.id)
    # Same-project idempotent re-assign still succeeds.
    env.assign_project("draft", projects.DEFAULT_PROJECT_ID)

    # Deleted session cannot be re-assigned.
    env.delete_session("draft")
    with pytest.raises(ValueError, match="deleted"):
        env.assign_project("draft", a.id)
    assert projects.project_for_session("draft") is None


def test_workdir_fails_closed_on_registry_error_and_replaced_folder(
    env: SessionStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
):
    folder = tmp_path / "paper"
    folder.mkdir()
    env.create_session("s1", "main", project_path=str(folder))
    proj = projects.project_for_session("s1")

    # Replace folder at the same path -> both project_workdir_for and runtime_location_for reject it.
    shutil.rmtree(folder)
    folder.mkdir()
    assert _workdir.project_workdir_for("s1") is None
    assert _workdir.runtime_location_for("s1", use_context=False)["workdir"] is None
    assert _workdir.bound_project_execution_blocked("s1") == "replaced"

    # Unreadable registry must fail closed as "error", never return None.
    monkeypatch.setattr(
        projects,
        "project_for_session",
        lambda _sid: (_ for _ in ()).throw(projects.ProjectStoreError("registry unreadable")),
    )
    assert _workdir.bound_project_execution_blocked("s1") == "error"
    assert proj is not None
