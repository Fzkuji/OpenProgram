"""Turn-end shadow-git wiring (dispatcher/finalize.commit_turn_to_shadow_git).

Covers the contract the file-review UI depends on: after a turn that
touched files, the project's shadow repo holds a commit for it and the
assistant node carries the before/after sha pair.
"""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from openprogram.runtime.conversation.turn_runtime.finalize import (
    commit_turn_to_shadow_git,
    persist_turn_file_summary,
)
from openprogram.state.store.session.session_store import SessionStore
from openprogram.state.store.snapshot.checkpoint import CheckpointStore


@pytest.fixture
def store(tmp_path: Path, monkeypatch) -> SessionStore:
    s = SessionStore(root_path=tmp_path / "sessions")
    monkeypatch.setattr(
        'openprogram.state.store.session.session_store.shared._default_store', s, raising=False,
    )
    monkeypatch.setattr(
        'openprogram.state.store.session.session_store.shared._default_store', s,
        raising=False,
    )
    # `openprogram.state.store.default_store` is normally a lazy __getattr__
    # re-export, but other suites setattr a real attribute onto the
    # module, which permanently shadows the lazy hook. Pin it here so
    # this file passes standalone AND after those suites have run.
    monkeypatch.setattr(
        "openprogram.state.store.default_store", lambda: s, raising=False,
    )
    return s


def _seed(store: SessionStore, session_id: str, msg_id: str) -> None:
    store.create_session(session_id, agent_id="main", title="t")
    store.append_message(session_id, {
        "id": "u1", "role": "user", "content": "go", "timestamp": 1.0,
    })
    store.append_message(session_id, {
        "id": msg_id, "role": "assistant", "content": "ok",
        "predecessor": "u1", "timestamp": 2.0,
    })


def test_exact_mutation_summary_is_persisted(store, tmp_path):
    session_id, msg_id = "s_summary", "u1_reply"
    _seed(store, session_id, msg_id)
    target = tmp_path / "app.py"
    target.write_text("one\n", encoding="utf-8")
    journal = CheckpointStore(store._session_dir(session_id))
    journal.backup_before_edit(msg_id, str(target))
    target.write_text("one\ntwo\n", encoding="utf-8")
    journal.commit_after_edit(msg_id, str(target), operation="edit", after=target.read_bytes())

    summary = persist_turn_file_summary(session_id, msg_id)

    assert summary == {
        "version": 2,
        "files": [{
            "path": str(target),
            "op": "modify",
            "added": 1,
            "removed": 0,
            "binary": False,
            "diff_state": "available",
            "recoverability": "exact",
            "unavailable_reason": None,
        }],
        "file_count": 1,
        "added": 1,
        "removed": 0,
        "recoverability": "exact",
    }
    fresh = SessionStore(root_path=store.root_path)
    _git, index = fresh._open(session_id)
    assert index.nodes_by_id[msg_id].metadata["turn_files"] == summary


def test_mutation_summary_embeds_the_card_row_cap(store, tmp_path):
    session_id, msg_id = "s_summary_many", "u1_reply"
    _seed(store, session_id, msg_id)
    journal = CheckpointStore(store._session_dir(session_id))
    for number in range(25):
        target = tmp_path / f"f{number}.py"
        target.write_text("before\n", encoding="utf-8")
        journal.backup_before_edit(msg_id, str(target))
        target.write_text("after\n", encoding="utf-8")
        journal.commit_after_edit(msg_id, str(target), operation="edit", after=target.read_bytes())

    summary = persist_turn_file_summary(session_id, msg_id)

    # Bounded at the chat card's 20-row cap; totals still cover every file.
    assert summary["file_count"] == 25
    assert len(summary["files"]) == 20
    assert summary["added"] == 25
    assert summary["removed"] == 25


def test_commit_stamps_node_and_produces_diff(store, tmp_path):
    session_id, msg_id = "s_fin", "u1_reply"
    _seed(store, session_id, msg_id)

    project = tmp_path / "proj"
    project.mkdir()
    target = project / "app.py"
    target.write_text("first\n")

    # A turn: checkpoint before the edit, then edit.
    CheckpointStore(store._session_dir(session_id)).backup_before_edit(
        msg_id, str(target))
    target.write_text("first\nsecond\n")

    shadow_root = tmp_path / "shadow"
    shadow_root.mkdir()
    with patch("openprogram.state.store.shadow_git.store._shadow_root",
               return_value=shadow_root), \
         patch("openprogram.state.project_commit._project_for",
               return_value=SimpleNamespace(path=str(project))):
        sha = commit_turn_to_shadow_git(session_id, msg_id, "make an edit")

    assert sha

    _git, idx = store._open(session_id)
    meta = (idx.nodes_by_id[msg_id].metadata or {}).get("shadow_git")
    assert meta is not None
    assert meta["repo"] == str(project)
    assert meta["after"] == sha

    # The recorded shas yield a real diff of this turn.
    from openprogram.state.store.shadow_git.store import ShadowGitStore
    with patch("openprogram.state.store.shadow_git.store._shadow_root",
               return_value=shadow_root):
        diff = ShadowGitStore(str(project)).diff(
            meta["before"] or "4b825dc642cb6eb9a060e54bf8d69288fbee4904",
            meta["after"],
        )
    assert "+second" in diff


def test_stamp_survives_reload(store, tmp_path):
    """The stamp is written to the node's history file, not just memory."""
    session_id, msg_id = "s_fin_persist", "u1_reply"
    _seed(store, session_id, msg_id)

    project = tmp_path / "proj"
    project.mkdir()
    target = project / "a.py"
    target.write_text("x\n")
    CheckpointStore(store._session_dir(session_id)).backup_before_edit(
        msg_id, str(target))
    target.write_text("y\n")

    shadow_root = tmp_path / "shadow"
    shadow_root.mkdir()
    with patch("openprogram.state.store.shadow_git.store._shadow_root",
               return_value=shadow_root), \
         patch("openprogram.state.project_commit._project_for",
               return_value=SimpleNamespace(path=str(project))):
        assert commit_turn_to_shadow_git(session_id, msg_id, "edit")

    fresh = SessionStore(root_path=store.root_path)
    _git, idx = fresh._open(session_id)
    assert (idx.nodes_by_id[msg_id].metadata or {}).get("shadow_git")


def test_no_project_falls_back_to_working_root(store, tmp_path):
    """A session bound to NO project still gets a shadow commit + stamp.

    Most real sessions are in no project's ``session_ids``, so requiring
    a bound project meant the stamp was never written and every diff fell
    back to the approximate difflib path.
    """
    session_id, msg_id = "s_fin_noproj", "u1_reply"
    _seed(store, session_id, msg_id)

    project = tmp_path / "workroot"
    project.mkdir()
    target = project / "app.py"
    target.write_text("first\n")
    CheckpointStore(store._session_dir(session_id)).backup_before_edit(
        msg_id, str(target))
    target.write_text("first\nsecond\n")

    shadow_root = tmp_path / "shadow"
    shadow_root.mkdir()
    with patch("openprogram.state.store.shadow_git.store._shadow_root",
               return_value=shadow_root), \
         patch("openprogram.state.project_commit._project_for",
               return_value=None), \
         patch("openprogram.state.worktree.context.current_worktree_path",
               return_value=str(project)):
        sha = commit_turn_to_shadow_git(session_id, msg_id, "edit")

    assert sha
    _git, idx = store._open(session_id)
    meta = (idx.nodes_by_id[msg_id].metadata or {}).get("shadow_git")
    assert meta is not None
    assert meta["after"] == sha
    assert Path(meta["repo"]) == project.resolve()


def test_no_project_no_workdir_uses_common_ancestor(store, tmp_path):
    """With no project AND no resolvable cwd, the changed paths' own
    common ancestor becomes the root — otherwise ``_safe_rel`` would skip
    every path and we'd silently commit nothing."""
    session_id, msg_id = "s_fin_ancestor", "u1_reply"
    _seed(store, session_id, msg_id)

    project = tmp_path / "loose"
    (project / "pkg").mkdir(parents=True)
    target = project / "pkg" / "mod.py"
    target.write_text("a\n")
    CheckpointStore(store._session_dir(session_id)).backup_before_edit(
        msg_id, str(target))
    target.write_text("a\nb\n")

    shadow_root = tmp_path / "shadow"
    shadow_root.mkdir()
    with patch("openprogram.state.store.shadow_git.store._shadow_root",
               return_value=shadow_root), \
         patch("openprogram.state.project_commit._project_for",
               return_value=None), \
         patch("openprogram.state.worktree.context.current_worktree_path",
               return_value=None), \
         patch("openprogram.runtime.conversation.session_settings.workdir.project_workdir_for",
               return_value=None):
        assert commit_turn_to_shadow_git(session_id, msg_id, "edit")


def test_turn_touching_no_files_is_noop(store, tmp_path):
    session_id, msg_id = "s_fin_nofiles", "u1_reply"
    _seed(store, session_id, msg_id)
    project = tmp_path / "proj"
    project.mkdir()
    with patch("openprogram.state.project_commit._project_for",
               return_value=SimpleNamespace(path=str(project))):
        assert commit_turn_to_shadow_git(session_id, msg_id, "x") is None


def test_failure_is_swallowed(store):
    """A shadow-git blowup must never propagate into the turn."""
    with patch("openprogram.state.project_commit._project_for",
               side_effect=RuntimeError("boom")):
        assert commit_turn_to_shadow_git("s", "m", "x") is None


@pytest.mark.parametrize("text,summary", [
    ("", "turn"), (None, "turn"), (" \n\t", "turn"), ("  first line\nsecond line", "first line"), ("x" * 80, "x" * 60),
])
def test_a_turn_without_text_still_names_its_record(text, summary):
    from openprogram.runtime.conversation.turn_runtime.finalize import _turn_summary

    assert _turn_summary(text) == summary


def test_a_turn_that_edits_a_path_past_the_windows_limit_is_stamped(store, tmp_path):
    from openprogram.host._platform.filesystem import filesystem_path

    session_id, msg_id = "s_long", "u1_reply"
    _seed(store, session_id, msg_id)
    folder = tmp_path / "proj"
    while len(str(folder)) < 270:
        folder = folder / "folder-name"
    target, beside = folder / "app.py", tmp_path / "proj" / "beside.py"
    Path(filesystem_path(folder)).mkdir(parents=True)
    journal = CheckpointStore(store._session_dir(session_id))
    for path in (target, beside):
        Path(filesystem_path(path)).write_text("first\n")
        journal.backup_before_edit(msg_id, str(path))
        Path(filesystem_path(path)).write_text("second\n")

    sha = commit_turn_to_shadow_git(session_id, msg_id, "edit")

    assert sha
    _git, index = store._open(session_id)
    stamp = index.nodes_by_id[msg_id].metadata["shadow_git"]
    from openprogram.state.store.shadow_git import ShadowGitStore
    rows = ShadowGitStore(stamp["repo"]).name_status(stamp["before"], stamp["after"])
    assert {Path(row["rel"]).name for row in rows} == {"app.py", "beside.py"}
