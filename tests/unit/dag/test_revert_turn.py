"""Unit tests for openprogram.runtime.conversation.rewinds.revert.revert_turn.

Drives the CheckpointStore directly (no real dispatcher needed) — the
unit under test is the wiring between SessionStore + CheckpointStore +
DAG metadata stamping.
"""
from __future__ import annotations

import os
from contextlib import contextmanager
from pathlib import Path

import pytest

from openprogram.runtime.conversation.rewinds.revert import reapply_turn, revert_turn
from openprogram.state.store.session.session_store import SessionStore
from openprogram.state.store.snapshot.checkpoint import CheckpointStore
from openprogram.state.store.snapshot.checkpoint import store as checkpoint_store


@pytest.fixture
def store_with_session(tmp_path: Path, monkeypatch):
    """Build a SessionStore rooted under tmp_path and install it as the
    default_store singleton so revert_turn picks it up."""
    store = SessionStore(root_path=tmp_path / "sessions")
    monkeypatch.setattr(
        'openprogram.state.store.session.session_store.shared._default_store', store,
        raising=False,
    )
    return store


def _seed_session(store: SessionStore, session_id: str, assistant_msg_id: str,
                  user_msg_id: str = "u1") -> None:
    """Create a session with a user msg + assistant placeholder so the
    DAG has a node we can stamp ``reverted`` on."""
    store.create_session(session_id, agent_id="main", title="test")
    store.append_message(session_id, {
        "id": user_msg_id,
        "role": "user",
        "content": "edit foo.py please",
        "timestamp": 1.0,
    })
    store.append_message(session_id, {
        "id": assistant_msg_id,
        "role": "assistant",
        "content": "ok done",
        "predecessor": user_msg_id,
        "timestamp": 2.0,
    })


def _record_mutation(
    store: SessionStore,
    session_id: str,
    turn_id: str,
    target: Path,
    after: str,
) -> CheckpointStore:
    journal = CheckpointStore(store._session_dir(session_id))
    journal.backup_before_edit(turn_id, str(target))
    target.write_text(after, encoding="utf-8")
    journal.commit_after_edit(turn_id, str(target), operation="edit", after=target.read_bytes())
    return journal


def test_revert_restores_file_and_stamps_metadata(store_with_session, tmp_path):
    session_id = "s_revert_basic"
    assistant_msg_id = "u1_reply"
    store = store_with_session
    _seed_session(store, session_id, assistant_msg_id)

    # Pre-edit state.
    target = tmp_path / "work" / "foo.py"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("original")

    # Simulate a turn: back up, then mutate.
    session_dir = store._session_dir(session_id)
    backup = CheckpointStore(session_dir)
    backup.backup_before_edit(assistant_msg_id, str(target))
    target.write_text("agent overwrote it")
    backup.commit_after_edit(assistant_msg_id, str(target), operation="edit", after=target.read_bytes())

    # Revert.
    result = revert_turn(session_id, assistant_msg_id)

    assert not result.get("error")
    assert str(target) in result["restored_paths"]
    assert target.read_text() == "original"
    assert result["metadata_stamped"] is True

    # DAG node was stamped.
    pair = store._open(session_id)
    assert pair is not None
    _git, idx = pair
    node = idx.nodes_by_id.get(assistant_msg_id)
    assert node is not None
    assert (node.metadata or {}).get("reverted") is True
    assert (node.metadata or {}).get("reverted_at") is not None
    assert str(target) in (node.metadata or {}).get("reverted_paths", [])


def test_revert_keeps_what_another_process_wrote_on_the_reply(store_with_session, tmp_path, monkeypatch):
    from openprogram.runtime.conversation.rewinds import history_ownership

    session_id, turn_id = "s_meanwhile", "u1_reply"
    _seed_session(store_with_session, session_id, turn_id)
    target = tmp_path / "foo.py"
    target.write_text("original", encoding="utf-8")
    _record_mutation(store_with_session, session_id, turn_id, target, "changed")
    closure = history_ownership.owned_change_set_closure

    def another_process_writes(*args):
        SessionStore(root_path=tmp_path / "sessions").merge_node_metadata(session_id, turn_id, {"rating": "up"})
        return closure(*args)

    monkeypatch.setattr(history_ownership, "owned_change_set_closure", another_process_writes)

    assert revert_turn(session_id, turn_id)["metadata_stamped"] is True

    reply = SessionStore(root_path=tmp_path / "sessions").get_node(session_id, turn_id)
    assert (reply.metadata["rating"], reply.metadata["reverted"]) == ("up", True)


def test_revert_unknown_session_returns_error(store_with_session):
    result = revert_turn("nope", "u1_reply")
    assert result["restored_paths"] == []
    assert "unknown session" in (result.get("error") or "")


def test_revert_missing_args_returns_error(store_with_session):
    result = revert_turn("", "")
    assert result["restored_paths"] == []
    assert "required" in (result.get("error") or "")


def test_revert_with_no_backed_files_is_noop(store_with_session):
    session_id = "s_revert_empty"
    assistant_msg_id = "u9_reply"
    _seed_session(store_with_session, session_id, assistant_msg_id, user_msg_id="u9")
    result = revert_turn(session_id, assistant_msg_id)
    assert result["restored_paths"] == []
    assert result["metadata_stamped"] is False
    assert "no committed mutations" in result["error"]


def test_revert_blocks_later_file_change_without_writing(store_with_session, tmp_path):
    session_id, turn_id = "s_conflict", "u1_reply"
    _seed_session(store_with_session, session_id, turn_id)
    target = tmp_path / "conflict.py"
    target.write_text("before\n", encoding="utf-8")
    _record_mutation(store_with_session, session_id, turn_id, target, "agent\n")
    target.write_text("user later\n", encoding="utf-8")

    result = revert_turn(session_id, turn_id)

    assert result["status"] == "blocked"
    assert result["restored_paths"] == []
    assert result["conflicts"] == [str(target)]
    assert target.read_text(encoding="utf-8") == "user later\n"
    assert result["metadata_stamped"] is False


def test_revert_does_not_delete_changed_created_file(store_with_session, tmp_path):
    session_id, turn_id = "s_created_conflict", "u1_reply"
    _seed_session(store_with_session, session_id, turn_id)
    target = tmp_path / "created.py"
    journal = CheckpointStore(store_with_session._session_dir(session_id))
    journal.backup_before_edit(turn_id, str(target))
    target.write_text("agent created\n", encoding="utf-8")
    journal.commit_after_edit(turn_id, str(target), operation="add", after=target.read_bytes())
    target.write_text("user replaced\n", encoding="utf-8")

    result = revert_turn(session_id, turn_id)

    assert result["status"] == "blocked"
    assert result["restored_paths"] == []
    assert target.read_text(encoding="utf-8") == "user replaced\n"


def test_mid_apply_failure_rolls_back_every_file(
    store_with_session, tmp_path, monkeypatch,
):
    session_id, turn_id = "s_rollback", "u1_reply"
    _seed_session(store_with_session, session_id, turn_id)
    first = tmp_path / "first.py"
    second = tmp_path / "second.py"
    first.write_text("first before\n", encoding="utf-8")
    second.write_text("second before\n", encoding="utf-8")
    _record_mutation(store_with_session, session_id, turn_id, first, "first after\n")
    journal = _record_mutation(
        store_with_session, session_id, turn_id, second, "second after\n",
    )
    original_apply = CheckpointStore._apply_state
    failed = {"value": False}

    def fail_second_once(
        self, path, state, backup_dir, transaction_id, expected_current=None,
    ):
        if Path(path) == second and not failed["value"]:
            failed["value"] = True
            raise OSError("injected second-file failure")
        return original_apply(
            self, path, state, backup_dir, transaction_id, expected_current,
        )

    monkeypatch.setattr(CheckpointStore, "_apply_state", fail_second_once)

    result = revert_turn(session_id, turn_id)

    assert result["status"] == "rolled_back"
    assert result["restored_paths"] == []
    assert first.read_text(encoding="utf-8") == "first after\n"
    assert second.read_text(encoding="utf-8") == "second after\n"
    assert result["metadata_stamped"] is False
    assert journal.list_mutations(turn_id)


def test_revert_is_idempotent_and_reapply_restores_after_image(
    store_with_session, tmp_path,
):
    session_id, turn_id = "s_reapply", "u1_reply"
    _seed_session(store_with_session, session_id, turn_id)
    target = tmp_path / "redo.py"
    target.write_text("before\n", encoding="utf-8")
    _record_mutation(store_with_session, session_id, turn_id, target, "after\n")

    first = revert_turn(session_id, turn_id, idempotency_key="undo-1")
    repeated = revert_turn(session_id, turn_id, idempotency_key="undo-1")
    redone = reapply_turn(session_id, turn_id, idempotency_key="redo-1")

    assert first["status"] == "committed"
    assert repeated["transaction_id"] == first["transaction_id"]
    assert target.read_text(encoding="utf-8") == "after\n"
    assert redone["status"] == "committed"
    assert redone["restored_paths"] == [str(target)]
    _git, index = store_with_session._open(session_id)
    assert index.nodes_by_id[turn_id].metadata["reverted"] is False


def test_missing_rollback_blob_is_unavailable_before_any_write(
    store_with_session, tmp_path,
):
    session_id, turn_id = "s_missing_rollback", "u1_reply"
    _seed_session(store_with_session, session_id, turn_id)
    first = tmp_path / "first.py"
    second = tmp_path / "second.py"
    first.write_text("first before\n", encoding="utf-8")
    second.write_text("second before\n", encoding="utf-8")
    journal = _record_mutation(
        store_with_session, session_id, turn_id, first, "first after\n",
    )
    _record_mutation(
        store_with_session, session_id, turn_id, second, "second after\n",
    )
    first_mutation = journal.list_mutations(turn_id)[0]
    from openprogram.state.store.snapshot.checkpoint.paths import turn_backup_dir
    missing = turn_backup_dir(
        store_with_session._session_dir(session_id), turn_id,
    ) / first_mutation["after"]["blob_ref"]
    missing.unlink()

    result = revert_turn(session_id, turn_id)

    assert result["status"] == "unavailable"
    assert result["restored_paths"] == []
    assert first.read_text(encoding="utf-8") == "first after\n"
    assert second.read_text(encoding="utf-8") == "second after\n"


def test_history_lock_is_stable_for_overlapping_action_sets(tmp_path, monkeypatch):
    monkeypatch.setattr("openprogram.state.paths.get_state_dir", lambda: tmp_path / "state")
    first_store = CheckpointStore(tmp_path / "sessions" / "one")
    second_store = CheckpointStore(tmp_path / "sessions" / "two")
    path = str(tmp_path / "workspace" / "a" / "x.py")
    other = str(tmp_path / "workspace" / "b" / "y.py")
    assert first_store._workspace_lock_path() == second_store._workspace_lock_path()
    assert first_store._workspace_lock_path().name == "history.lock"
    assert path != other  # action-set shape does not enter lock identity


def test_plan_change_after_prepare_aborts_without_writing(
    store_with_session, tmp_path, monkeypatch,
):
    session_id, turn_id = "s_stale_plan", "u1_reply"
    _seed_session(store_with_session, session_id, turn_id)
    first = tmp_path / "first.py"
    second = tmp_path / "second.py"
    first.write_text("first before\n", encoding="utf-8")
    second.write_text("second before\n", encoding="utf-8")
    journal = _record_mutation(
        store_with_session, session_id, turn_id, first, "first after\n",
    )
    original_lock = journal._workspace_lock

    @contextmanager
    def add_mutation_before_replan(paths):
        with original_lock(paths):
            _record_mutation(
                store_with_session,
                session_id,
                turn_id,
                second,
                "second after\n",
            )
            yield

    monkeypatch.setattr(journal, "_workspace_lock", add_mutation_before_replan)

    result = journal.apply_history_operation(
        turn_id, "revert", idempotency_key="stale-plan",
    )

    assert result["status"] == "aborted"
    assert result["error"] == "stale_plan"
    assert result["restored_paths"] == []
    assert first.read_text(encoding="utf-8") == "first after\n"
    assert second.read_text(encoding="utf-8") == "second after\n"


def test_external_write_at_final_mutation_point_is_preserved(
    store_with_session, tmp_path, monkeypatch,
):
    session_id, turn_id = "s_final_toctou", "u1_reply"
    _seed_session(store_with_session, session_id, turn_id)
    target = tmp_path / "race.py"
    target.write_text("before\n", encoding="utf-8")
    _record_mutation(store_with_session, session_id, turn_id, target, "after\n")
    original_apply = CheckpointStore._apply_state
    injected = {"value": False}

    def inject_external_write(
        self, path, state, backup_dir, transaction_id, expected_current=None,
    ):
        if not injected["value"]:
            injected["value"] = True
            Path(path).write_text("external-after-preflight\n", encoding="utf-8")
        return original_apply(
            self, path, state, backup_dir, transaction_id, expected_current,
        )

    monkeypatch.setattr(CheckpointStore, "_apply_state", inject_external_write)

    result = revert_turn(session_id, turn_id)

    assert result["status"] == "recovery_required"
    assert result["restored_paths"] == []
    assert target.read_text(encoding="utf-8") == "external-after-preflight\n"


def test_external_open_fd_write_after_guard_validation_is_preserved(
    store_with_session, tmp_path, monkeypatch,
):
    session_id, turn_id = "s_open_fd_toctou", "u1_reply"
    _seed_session(store_with_session, session_id, turn_id)
    target = tmp_path / "race-open.py"
    target.write_text("before\n", encoding="utf-8")
    _record_mutation(store_with_session, session_id, turn_id, target, "after\n")
    publish = checkpoint_store.publish_new_file
    injected = {"value": False}

    def inject_guard_write(source, destination, *args, **kwargs):
        if not injected["value"] and str(destination) in {str(target), target.name}:
            guards = list(target.parent.glob(f".{target.name}.*.guard"))
            assert len(guards) == 1
            guards[0].write_text("external-open-fd\n", encoding="utf-8")
            injected["value"] = True
        return publish(source, destination, *args, **kwargs)

    monkeypatch.setattr(checkpoint_store, "publish_new_file", inject_guard_write)

    result = revert_turn(session_id, turn_id)

    assert result["status"] == "recovery_required"
    assert result["restored_paths"] == []
    assert target.read_text(encoding="utf-8") == "external-open-fd\n"
    artifacts = list(target.parent.glob(f".{target.name}.*.applied"))
    assert len(artifacts) == 1
    assert artifacts[0].read_text(encoding="utf-8") == "before\n"


def test_one_file_of_a_turn_is_undone_and_brought_back_by_itself(store_with_session, tmp_path):
    session_id, turn_id = "s_one_file", "u1_reply"
    store = store_with_session
    _seed_session(store, session_id, turn_id)
    edited, created, busy = (tmp_path / "work" / name for name in ("edited.py", "created.py", "busy.py"))
    edited.parent.mkdir()
    edited.write_text("before", encoding="utf-8")
    busy.write_text("before", encoding="utf-8")
    journal = _record_mutation(store, session_id, turn_id, edited, "first")
    _record_mutation(store, session_id, turn_id, edited, "second")
    journal.backup_before_edit(turn_id, str(created))
    created.write_text("new", encoding="utf-8")
    journal.commit_after_edit(turn_id, str(created), operation="write", after=b"new")
    _record_mutation(store, session_id, turn_id, busy, "after")
    store.merge_node_metadata(session_id, turn_id, {"turn_files": {
        "version": 1, "files": [{"path": str(path), "op": "edit"} for path in (edited, created, busy)]}})

    def marked() -> list[str]:
        metadata = store.get_node(session_id, turn_id).metadata
        assert not metadata.get("reverted")
        return [Path(row["path"]).name for row in metadata["turn_files"]["files"] if row.get("reverted")]

    # A file somebody changed since is no obstacle to undoing another one.
    busy.write_text("mine", encoding="utf-8")
    assert revert_turn(session_id, turn_id, path="work/created.py")["restored_paths"] == [str(created)]
    assert not created.exists() and edited.read_text(encoding="utf-8") == "second"
    assert revert_turn(session_id, turn_id, path=str(edited))["status"] == "committed"
    assert edited.read_text(encoding="utf-8") == "before", "all the turn did to it, not its last edit"
    assert marked() == ["edited.py", "created.py"]
    assert revert_turn(session_id, turn_id, path=str(busy))["conflicts"] == [str(busy)]
    assert "not recorded" in revert_turn(session_id, turn_id, path="other.py")["error"]

    assert reapply_turn(session_id, turn_id, path=str(created))["status"] == "committed"
    assert created.read_text(encoding="utf-8") == "new" and marked() == ["edited.py"]
    assert {Path(path).name for _turn, path in journal.restored_writes()} == {"edited.py"}

    # The whole turn can still be undone: a file undone before is as it should be.
    busy.write_text("after", encoding="utf-8")
    assert revert_turn(session_id, turn_id)["status"] == "committed"
    assert not created.exists() and busy.read_text(encoding="utf-8") == "before"
    assert reapply_turn(session_id, turn_id)["status"] == "committed"
    assert edited.read_text(encoding="utf-8") == "second" and created.exists()
    assert marked() == []


def test_a_name_that_ends_two_paths_means_the_file_in_the_folder_itself(store_with_session, tmp_path):
    session_id, turn_id = "s_two_readmes", "u1_reply"
    _seed_session(store_with_session, session_id, turn_id)
    root, nested, *same_depth = (tmp_path / name for name in ("README.md", "docs/README.md", "a/x.md", "b/x.md"))
    for path in (nested, root, *same_depth):
        path.parent.mkdir(exist_ok=True)
        path.write_text("before", encoding="utf-8")
        _record_mutation(store_with_session, session_id, turn_id, path, "after")

    assert revert_turn(session_id, turn_id, path="README.md")["restored_paths"] == [str(root)]
    assert nested.read_text(encoding="utf-8") == "after"
    assert "not recorded" in revert_turn(session_id, turn_id, path="x.md")["error"], "neither is guessed"


@pytest.mark.parametrize("edited", [False, True])
def test_undoing_a_moved_file_never_loses_its_content(store_with_session, tmp_path, edited):
    session_id, turn_id = "s_moved", "u1_reply"
    _seed_session(store_with_session, session_id, turn_id)
    old, new = tmp_path / "old.py", tmp_path / "new.py"
    old.write_text("content", encoding="utf-8")
    after = "content, edited" if edited else "content"
    journal = _record_mutation(store_with_session, session_id, turn_id, new, after)
    journal.backup_before_edit(turn_id, str(old))
    old.unlink()
    journal.commit_after_edit(turn_id, str(old), operation="delete", after=None)

    result = revert_turn(session_id, turn_id, path=str(new))

    if edited:
        assert result["error"] == "made_beside_removed_files"
        assert new.read_text(encoding="utf-8") == after
        assert revert_turn(session_id, turn_id)["status"] == "committed"
    assert old.read_text(encoding="utf-8") == "content" and not new.exists()
