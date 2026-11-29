"""Exact journal Review scopes, bounded diffs, Undo and Reapply."""
from __future__ import annotations

import asyncio
import hashlib
import json
import re
from pathlib import Path
import subprocess

import pytest

from openprogram.state.store.session.session_store import SessionStore
from openprogram.state.store.snapshot.checkpoint import CheckpointStore
from openprogram.interfaces.server.websocket_actions import turn_files as tf
from openprogram.interfaces.server.websocket_actions.turn_files import scope as turn_files_scope


class FakeWS:
    """Collects the JSON frames a handler sends."""

    def __init__(self) -> None:
        self.sent: list[dict] = []

    async def send_text(self, text: str) -> None:
        self.sent.append(json.loads(text))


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
    # See test_finalize_shadow_git: other suites shadow the lazy
    # `openprogram.state.store.default_store` re-export with a real attribute.
    monkeypatch.setattr(
        "openprogram.state.store.default_store", lambda: s, raising=False,
    )
    return s


def _seed(store: SessionStore, session_id: str, assistant_msg_id: str) -> None:
    store.create_session(session_id, agent_id="main", title="test")
    store.append_message(session_id, {
        "id": "u1", "role": "user", "content": "edit it", "timestamp": 1.0,
    })
    store.append_message(session_id, {
        "id": assistant_msg_id, "role": "assistant", "content": "done",
        "predecessor": "u1", "timestamp": 2.0,
    })


def _run(coro):
    return asyncio.run(coro)


# -------------------------------------------------------------- revert

def test_revert_turn_action_restores_and_reports(store, tmp_path):
    session_id, msg_id = "s_revert", "u1_reply"
    _seed(store, session_id, msg_id)

    target = tmp_path / "foo.py"
    target.write_text("original\n")
    CheckpointStore(store._session_dir(session_id)).backup_before_edit(
        msg_id, str(target))
    target.write_text("agent wrote this\n")
    CheckpointStore(store._session_dir(session_id)).commit_after_edit(
        msg_id, str(target), operation="edit",
    )

    ws = FakeWS()
    _run(tf.handle_revert_turn(ws, {
        "session_id": session_id, "msg_id": msg_id,
    }))

    data = ws.sent[0]["data"]
    assert ws.sent[0]["type"] == "revert_turn_result"
    assert str(target) in data["reverted_paths"]
    assert data["errors"] == []
    assert target.read_text() == "original\n"


def test_revert_turn_action_reports_error(store):
    ws = FakeWS()
    _run(tf.handle_revert_turn(ws, {
        "session_id": "nope", "msg_id": "u1_reply",
    }))
    data = ws.sent[0]["data"]
    assert data["reverted_paths"] == []
    assert data["errors"]


def test_actions_registered():
    assert set(tf.ACTIONS) == {
        "review_scope", "review_file_diff", "review_revert_hunk", "review_stage", "review_agent", "review_agent_cancel", "review_agent_wait",
        "turn_history_state", "turn_operation_status", "revert_turn", "reapply_turn",
    }


def test_revert_turn_rejects_active_run(store, monkeypatch):
    from openprogram.interfaces.server import server as _server

    # Only the branches whose line holds the turn have to be free: here the
    # selected one, which is running.
    monkeypatch.setattr(_server, "_is_selected_run_active", lambda _session_id: True)
    ws = FakeWS()
    _run(tf.handle_revert_turn(ws, {
        "session_id": "busy", "msg_id": "u1_reply",
    }))

    data = ws.sent[0]["data"]
    assert data["status"] == "blocked"
    assert data["reverted_paths"] == []
    assert data["errors"] == ["run_active"]


def test_reapply_turn_restores_after_image(store, tmp_path, monkeypatch):
    from openprogram.interfaces.server import server as _server

    monkeypatch.setattr(_server, "_is_run_active", lambda _session_id: False)
    session_id, msg_id = "s_ws_redo", "u1_reply"
    _seed(store, session_id, msg_id)
    target = tmp_path / "redo.py"
    target.write_text("before\n", encoding="utf-8")
    journal = CheckpointStore(store._session_dir(session_id))
    journal.backup_before_edit(msg_id, str(target))
    target.write_text("after\n", encoding="utf-8")
    journal.commit_after_edit(msg_id, str(target), operation="edit")
    undo_ws = FakeWS()
    _run(tf.handle_revert_turn(undo_ws, {
        "session_id": session_id,
        "msg_id": msg_id,
        "idempotency_key": "undo-ws",
    }))
    assert target.read_text(encoding="utf-8") == "before\n"

    redo_ws = FakeWS()
    _run(tf.handle_reapply_turn(redo_ws, {
        "session_id": session_id,
        "msg_id": msg_id,
        "idempotency_key": "redo-ws",
    }))

    data = redo_ws.sent[0]["data"]
    assert data["status"] == "committed"
    assert data["reapplied_paths"] == [str(target)]
    assert data["errors"] == []
    assert target.read_text(encoding="utf-8") == "after\n"


def test_turn_scope_uses_summary_embedded_on_history_node(store, tmp_path):
    session_id, msg_id = "s_embedded", "u1_reply"
    _seed(store, session_id, msg_id)
    target = tmp_path / "embedded.py"
    _git, index = store._open(session_id)
    index.nodes_by_id[msg_id].metadata = {
        **(index.nodes_by_id[msg_id].metadata or {}),
        "turn_files": {
            "version": 2,
            "file_count": 1,
            "added": 3,
            "removed": 1,
            "files": [{
                "path": str(target), "op": "modify", "added": 3,
                "removed": 1, "binary": False, "diff_state": "available",
                "recoverability": "exact", "unavailable_reason": None,
            }],
        },
    }

    ws = FakeWS()
    _run(tf.handle_review_scope(ws, {
        "session_id": session_id, "scope": "turn", "assistant_msg_id": msg_id,
    }))

    data = ws.sent[0]["data"]
    assert data["status"] == "ready"
    assert data["source"] == "mutation_journal"
    assert data["file_count"] == 1
    assert data["files"][0]["added"] == 3


def test_turn_scope_reads_journal_when_embedded_summary_is_bounded(store, tmp_path):
    """Regression: a 3-row summary counting 12 files listed only 3 rows."""
    session_id, msg_id = "s_bounded", "u1_reply"
    _seed(store, session_id, msg_id)
    journal = CheckpointStore(store._session_dir(session_id))
    targets = []
    for number in range(12):
        target = tmp_path / f"f{number:02d}.py"
        target.write_text("before\n", encoding="utf-8")
        journal.backup_before_edit(msg_id, str(target))
        target.write_text("after\n", encoding="utf-8")
        journal.commit_after_edit(msg_id, str(target), operation="edit")
        targets.append(target)
    _git, index = store._open(session_id)
    index.nodes_by_id[msg_id].metadata = {
        **(index.nodes_by_id[msg_id].metadata or {}),
        "turn_files": {
            "version": 2, "file_count": 12, "added": 12, "removed": 12,
            "files": [{
                "path": str(target), "op": "modify", "added": 1, "removed": 1,
                "binary": False, "diff_state": "available",
                "recoverability": "exact", "unavailable_reason": None,
            } for target in targets[:3]],
        },
    }

    ws = FakeWS()
    _run(tf.handle_review_scope(ws, {
        "session_id": session_id, "scope": "turn", "assistant_msg_id": msg_id,
    }))

    data = ws.sent[0]["data"]
    assert data["status"] == "ready"
    assert data["file_count"] == 12
    assert sorted(row["path"] for row in data["files"]) == sorted(
        str(target) for target in targets
    )


def test_branch_scope_excludes_sibling_turn_receipt(store, tmp_path):
    session_id = "s_branch_scope"
    _seed(store, session_id, "a1")
    active = tmp_path / "active.py"
    active.write_text("v0\n", encoding="utf-8")
    journal = CheckpointStore(store._session_dir(session_id))
    journal.backup_before_edit("a1", str(active))
    active.write_text("v1\n", encoding="utf-8")
    journal.commit_after_edit("a1", str(active), operation="edit")
    store.append_message(session_id, {
        "id": "u2", "role": "user", "content": "again", "predecessor": "a1",
    })
    store.append_message(session_id, {
        "id": "a2", "role": "assistant", "content": "done", "predecessor": "u2",
    })
    journal.backup_before_edit("a2", str(active))
    active.write_text("v2\n", encoding="utf-8")
    journal.commit_after_edit("a2", str(active), operation="edit")
    sibling = tmp_path / "sibling.py"
    sibling.write_text("before\n", encoding="utf-8")
    store.append_message(session_id, {
        "id": "fork-u", "role": "user", "content": "fork", "predecessor": "a1",
    })
    store.append_message(session_id, {
        "id": "fork-a", "role": "assistant", "content": "forked",
        "predecessor": "fork-u",
    })
    journal.backup_before_edit("fork-a", str(sibling))
    sibling.write_text("after\n", encoding="utf-8")
    journal.commit_after_edit("fork-a", str(sibling), operation="edit")
    store.set_head(session_id, "a2")

    result = tf._branch_scope(session_id)

    assert result["source"] == "mutation_journal"
    assert [row["path"] for row in result["files"]] == [str(active)]
    assert result["files"][0]["turn_ids"] == ["a1", "a2"]


def test_workspace_scope_excludes_gitignored_files(store, tmp_path, monkeypatch):
    root = tmp_path / "repo"
    root.mkdir()
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    subprocess.run(["git", "-C", str(root), "config", "user.email", "t@example.com"], check=True)
    subprocess.run(["git", "-C", str(root), "config", "user.name", "T"], check=True)
    (root / ".gitignore").write_text("ignored.log\n", encoding="utf-8")
    tracked = root / "tracked.py"
    tracked.write_text("before\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(root), "add", "."], check=True)
    subprocess.run(["git", "-C", str(root), "commit", "-qm", "base"], check=True)
    tracked.write_text("after\n", encoding="utf-8")
    (root / "visible.tmp").write_text("visible\n", encoding="utf-8")
    (root / "ignored.log").write_text("ignore me\n", encoding="utf-8")
    monkeypatch.setattr(tf, "_project_root", lambda _session_id: root)

    result = tf._workspace_scope("session")

    rels = {row["rel"] for row in result["files"]}
    assert rels == {"tracked.py", "visible.tmp"}
    assert result["source"] == "git"
    assert result["ignored_policy"] == "exclude_standard"


def test_workspace_diff_rejects_ignored_path_not_in_scope(store, tmp_path, monkeypatch):
    root = tmp_path / "repo-secret"
    root.mkdir()
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    subprocess.run(["git", "-C", str(root), "config", "user.email", "t@example.com"], check=True)
    subprocess.run(["git", "-C", str(root), "config", "user.name", "T"], check=True)
    (root / ".gitignore").write_text("*.env\n", encoding="utf-8")
    (root / "base.txt").write_text("base\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(root), "add", "."], check=True)
    subprocess.run(["git", "-C", str(root), "commit", "-qm", "base"], check=True)
    secret = root / "secret.env"
    secret.write_text("SECRET=hidden\n", encoding="utf-8")
    monkeypatch.setattr(tf, "_project_root", lambda _session_id: root)
    scope = tf._workspace_scope("session")

    result = tf._workspace_file_diff(
        "session", str(secret), scope["snapshot_id"],
    )

    assert result["diff"] == ""
    assert "not in workspace scope" in result["error"]
    ws = FakeWS()
    _run(tf.handle_review_file_diff(ws, {
        "session_id": "session", "scope": "unstaged",
        "path": str(secret), "snapshot_id": scope["snapshot_id"],
        "request_id": "ignored-probe",
    }))
    data = ws.sent[0]["data"]
    assert data["request_id"] == "ignored-probe"
    assert data["diff"] == ""
    assert "SECRET=hidden" not in json.dumps(data)
    visible_link = root / "visible-link"
    visible_link.symlink_to(secret)
    linked_scope = tf._workspace_scope("session")
    link_result = tf._workspace_file_diff(
        "session", str(visible_link), linked_scope["snapshot_id"],
    )
    direct_secret = tf._workspace_file_diff(
        "session", str(secret), linked_scope["snapshot_id"],
    )
    assert link_result["diff"] == ""
    assert "not a regular file" in link_result["error"]
    assert direct_secret["diff"] == ""
    assert "SECRET=hidden" not in json.dumps([link_result, direct_secret])


def test_branch_scope_reports_net_zero_as_no_change(store, tmp_path):
    session_id = "s_net_zero"
    _seed(store, session_id, "a1")
    target = tmp_path / "cycle.py"
    target.write_text("a\n", encoding="utf-8")
    journal = CheckpointStore(store._session_dir(session_id))
    journal.backup_before_edit("a1", str(target))
    target.write_text("b\n", encoding="utf-8")
    journal.commit_after_edit("a1", str(target), operation="edit")
    store.append_message(session_id, {
        "id": "u2", "role": "user", "content": "restore", "predecessor": "a1",
    })
    store.append_message(session_id, {
        "id": "a2", "role": "assistant", "content": "done", "predecessor": "u2",
    })
    journal.backup_before_edit("a2", str(target))
    target.write_text("a\n", encoding="utf-8")
    journal.commit_after_edit("a2", str(target), operation="edit")

    result = tf._branch_scope(session_id)

    assert result["files"] == []
    assert result["added"] == 0
    assert result["removed"] == 0


def test_workspace_scope_preserves_rename_identity(store, tmp_path, monkeypatch):
    root = tmp_path / "repo-rename"
    root.mkdir()
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    subprocess.run(["git", "-C", str(root), "config", "user.email", "t@example.com"], check=True)
    subprocess.run(["git", "-C", str(root), "config", "user.name", "T"], check=True)
    (root / "old.txt").write_text("same\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(root), "add", "."], check=True)
    subprocess.run(["git", "-C", str(root), "commit", "-qm", "base"], check=True)
    subprocess.run(["git", "-C", str(root), "mv", "old.txt", "new.txt"], check=True)
    monkeypatch.setattr(tf, "_project_root", lambda _session_id: root)

    assert tf._workspace_scope("session")["files"] == []
    result = tf._workspace_scope("session", segment="staged")

    assert result["files"][0]["op"] == "rename"
    assert result["files"][0]["old_rel"] == "old.txt"
    assert result["files"][0]["rel"] == "new.txt"
    assert result["files"][0]["added"] == 0
    assert result["files"][0]["removed"] == 0


def test_review_scope_pages_file_rows_and_echoes_request_id(store, tmp_path):
    session_id, msg_id = "s_scope_page", "u1_reply"
    _seed(store, session_id, msg_id)
    _git, index = store._open(session_id)
    rows = [{
        "path": str(tmp_path / f"f{number}.py"), "op": "modify",
        "added": 1, "removed": 0, "binary": False,
        "diff_state": "available", "recoverability": "exact",
    } for number in range(10_000)]
    index.nodes_by_id[msg_id].metadata = {
        **(index.nodes_by_id[msg_id].metadata or {}),
        "turn_files": {
            "version": 2, "files": rows, "file_count": 10_000,
            "added": 10_000, "removed": 0,
        },
    }
    ws = FakeWS()
    _run(tf.handle_review_scope(ws, {
        "session_id": session_id, "assistant_msg_id": msg_id,
        "scope": "turn", "cursor": "", "limit": 100,
        "request_id": "scope-request",
    }))

    data = ws.sent[0]["data"]
    assert data["request_id"] == "scope-request"
    assert len(data["files"]) == 100
    assert isinstance(data["next_cursor"], str)
    assert data["next_cursor"].startswith("rc_")
    assert data["file_count"] == 10_000
    assert len(json.dumps(data)) < 100_000


def test_review_scope_error_echoes_filter_context(store):
    ws = FakeWS()
    _run(tf.handle_review_scope(ws, {
        "session_id": "session", "scope": "unstaged",
        "category": "Invalid", "query": "needle", "sort": "path",
        "snapshot_id": "snapshot-old", "request_id": "error-request",
    }))

    data = ws.sent[0]["data"]
    assert data["status"] == "error"
    assert data["category"] == "Invalid"
    assert data["query"] == "needle"
    assert data["sort"] == "path"
    assert data["snapshot_id"] == "snapshot-old"


def test_review_scope_rejects_invalid_limit_and_cursor_with_context():
    ws = FakeWS()
    _run(tf.handle_review_scope(ws, {
        "session_id": "session", "scope": "unstaged", "category": "Code",
        "query": "needle", "sort": "recent", "limit": "20", "cursor": 4,
        "snapshot_id": "snapshot-old", "request_id": "invalid-request",
    }))

    data = ws.sent[0]["data"]
    assert data["status"] == "error"
    assert "limit must be an integer" in data["error"]
    assert "cursor must be a string" in data["error"]
    assert data["category"] == "Code"
    assert data["query"] == "needle"
    assert data["sort"] == "recent"
    assert data["snapshot_id"] == "snapshot-old"


def test_review_recent_sort_uses_mutation_sequence_then_turn_order():
    files = [
        {"path": "/z.py", "rel": "z.py", "latest_mutation_sequence": 2, "latest_turn_sequence": 9},
        {"path": "/a.py", "rel": "a.py", "latest_mutation_sequence": 4, "latest_turn_sequence": 1},
        {"path": "/m.py", "rel": "m.py", "latest_mutation_sequence": 4, "latest_turn_sequence": 3},
    ]

    assert [row["rel"] for row in tf._review_filter_files(files, "All", "", "recent")] == [
        "m.py", "a.py", "z.py",
    ]


def test_review_scope_filters_before_paging_and_invalidates_filter_snapshot(store, tmp_path):
    session_id, msg_id = "s_filtered_scope", "u1_reply"
    _seed(store, session_id, msg_id)
    _git, index = store._open(session_id)
    rows = []
    for number in range(240):
        if number % 3 == 0:
            rel = f"tests/test_{number}.py"
        elif number % 3 == 1:
            rel = f"docs/guide_{number}.md"
        else:
            rel = f"src/module_{number}.py"
        rows.append({
            "path": str(tmp_path / rel), "rel": rel, "op": "modify",
            "added": number, "removed": 1, "binary": False,
            "diff_state": "available", "recoverability": "exact",
        })
    index.nodes_by_id[msg_id].metadata = {
        **(index.nodes_by_id[msg_id].metadata or {}),
        "turn_files": {"version": 2, "files": rows, "file_count": len(rows)},
    }

    first_ws = FakeWS()
    _run(tf.handle_review_scope(first_ws, {
        "session_id": session_id, "assistant_msg_id": msg_id,
        "scope": "turn", "category": "Tests", "query": "test_",
        "sort": "path", "cursor": "", "limit": 20,
    }))
    first = first_ws.sent[0]["data"]
    assert first["status"] == "ready"
    assert first["file_count"] == 80
    assert first["added"] == sum(row["added"] for row in rows if row["rel"].startswith("tests/"))
    assert len(first["files"]) == 20
    assert all(row["rel"].startswith("tests/") for row in first["files"])
    assert first["next_cursor"].startswith("rc_")

    next_ws = FakeWS()
    _run(tf.handle_review_scope(next_ws, {
        "session_id": session_id, "assistant_msg_id": msg_id,
        "scope": "turn", "category": "Tests", "query": "test_",
        "sort": "path", "cursor": first["next_cursor"], "limit": 20,
        "snapshot_id": first["snapshot_id"],
    }))
    assert len(next_ws.sent[0]["data"]["files"]) == 20

    stale_ws = FakeWS()
    _run(tf.handle_review_scope(stale_ws, {
        "session_id": session_id, "assistant_msg_id": msg_id,
        "scope": "turn", "category": "Docs", "query": "guide_",
        "sort": "path", "cursor": first["next_cursor"], "limit": 20,
        "snapshot_id": first["snapshot_id"],
    }))
    assert stale_ws.sent[0]["data"]["status"] == "stale"
    assert stale_ws.sent[0]["data"]["error"] == "STALE_SNAPSHOT"
    assert stale_ws.sent[0]["data"]["category"] == "Docs"
    assert stale_ws.sent[0]["data"]["query"] == "guide_"
    assert stale_ws.sent[0]["data"]["sort"] == "path"
    assert stale_ws.sent[0]["data"]["snapshot_id"] == first["snapshot_id"]


def test_workspace_review_snapshot_rejects_worktree_content_change(store, tmp_path, monkeypatch):
    root = tmp_path / "snapshot-repo"
    root.mkdir()
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    subprocess.run(["git", "-C", str(root), "config", "user.email", "t@example.com"], check=True)
    subprocess.run(["git", "-C", str(root), "config", "user.name", "T"], check=True)
    target = root / "tracked.py"
    target.write_text("before\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(root), "add", "."], check=True)
    subprocess.run(["git", "-C", str(root), "commit", "-qm", "base"], check=True)
    target.write_text("after\n", encoding="utf-8")
    monkeypatch.setattr(tf, "_project_root", lambda _session_id: root)

    first = tf._workspace_scope("session", category="Code", query="tracked")
    assert first["status"] == "ready"
    assert first["files"][0]["base"]["kind"] == "blob"
    assert first["files"][0]["worktree"]["kind"] == "regular"
    diff = tf._workspace_file_diff("session", str(target), first["snapshot_id"])
    assert "after" in diff["diff"]
    subprocess.run(["git", "-C", str(root), "add", "tracked.py"], check=True)
    target.write_text("changed-after-snapshot\n", encoding="utf-8")

    ws = FakeWS()
    _run(tf.handle_review_scope(ws, {
        "session_id": "session", "scope": "unstaged", "category": "Code",
        "query": "tracked", "snapshot_id": first["snapshot_id"],
        "cursor": "", "limit": 100,
    }))
    data = ws.sent[0]["data"]
    assert data["status"] == "stale"
    assert data["error"] == "STALE_SNAPSHOT"


def test_workspace_review_page_stales_after_workspace_change(store, tmp_path, monkeypatch):
    from openprogram.interfaces.server.websocket_actions.turn_files import diff as turn_files_diff
    original_git_output = turn_files_diff._git_output
    git_calls = []

    def counted_git_output(*args, **kwargs):
        git_calls.append(args[1:])
        return original_git_output(*args, **kwargs)

    monkeypatch.setattr(turn_files_diff, "_git_output", counted_git_output)
    root = tmp_path / "workspace-page-repo"
    root.mkdir()
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    subprocess.run(["git", "-C", str(root), "config", "user.email", "t@example.com"], check=True)
    subprocess.run(["git", "-C", str(root), "config", "user.name", "T"], check=True)
    for number in range(120):
        (root / f"tracked_{number}.py").write_text("before\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(root), "add", "."], check=True)
    subprocess.run(["git", "-C", str(root), "commit", "-qm", "base"], check=True)
    for number in range(120):
        (root / f"tracked_{number}.py").write_text("after\n", encoding="utf-8")
    monkeypatch.setattr(tf, "_project_root", lambda _session_id: root)

    first_ws = FakeWS()
    _run(tf.handle_review_scope(first_ws, {
        "session_id": "session", "scope": "unstaged", "cursor": "", "limit": 20,
    }))
    first = first_ws.sent[0]["data"]
    assert first["status"] == "ready"
    assert first["next_cursor"].startswith("rc_")
    assert len(git_calls) <= 12, "review must batch Git reads rather than spawn per file"

    (root / "tracked_0.py").write_text("changed-after-page\n", encoding="utf-8")
    next_ws = FakeWS()
    _run(tf.handle_review_scope(next_ws, {
        "session_id": "session", "scope": "unstaged", "cursor": first["next_cursor"],
        "snapshot_id": first["snapshot_id"], "limit": 20,
    }))
    data = next_ws.sent[0]["data"]
    assert data["status"] == "stale"
    assert data["error"] == "STALE_SNAPSHOT"
    assert data["category"] == "All"
    assert data["query"] == ""
    assert data["sort"] == "path"


def test_workspace_review_splits_staged_and_unstaged_scopes(store, tmp_path, monkeypatch):
    root = tmp_path / "staged-worktree-repo"
    root.mkdir()
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    subprocess.run(["git", "-C", str(root), "config", "user.email", "t@example.com"], check=True)
    subprocess.run(["git", "-C", str(root), "config", "user.name", "T"], check=True)
    target = root / "tracked.py"
    target.write_text("base\n", encoding="utf-8")
    (root / "only_staged.py").write_text("one\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(root), "add", "."], check=True)
    subprocess.run(["git", "-C", str(root), "commit", "-qm", "base"], check=True)
    target.write_text("staged\n", encoding="utf-8")
    (root / "only_staged.py").write_text("two\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(root), "add", "."], check=True)
    target.write_text("unstaged\n", encoding="utf-8")
    (root / "new_file.py").write_text("fresh\n", encoding="utf-8")
    monkeypatch.setattr(tf, "_project_root", lambda _session_id: root)

    unstaged = tf._workspace_scope("session", segment="unstaged")
    staged = tf._workspace_scope("session", segment="staged")
    assert unstaged["scope"] == "unstaged" and staged["scope"] == "staged"
    assert {row["rel"]: row["op"] for row in unstaged["files"]} == {
        "tracked.py": "modify", "new_file.py": "add",
    }
    assert {row["rel"] for row in staged["files"]} == {"tracked.py", "only_staged.py"}
    assert all(row["added"] == 1 and row["removed"] == 1 for row in staged["files"])
    unstaged_diff = tf._workspace_file_diff("session", str(target), unstaged["snapshot_id"])["diff"]
    staged_diff = tf._workspace_file_diff("session", str(target), staged["snapshot_id"])["diff"]
    assert "-staged\n+unstaged" in unstaged_diff and "base\n" not in unstaged_diff
    assert "-base\n+staged" in staged_diff and "unstaged" not in staged_diff
    assert "[base-to-index]" in staged_diff and "[index-to-worktree]" in unstaged_diff


def _stage_repo(tmp_path, monkeypatch, name="stage-repo"):
    root = tmp_path / name
    root.mkdir()
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    subprocess.run(["git", "-C", str(root), "config", "user.email", "t@example.com"], check=True)
    subprocess.run(["git", "-C", str(root), "config", "user.name", "T"], check=True)
    target = root / "tracked.py"
    lines = [f"line {i}" for i in range(1, 21)]
    target.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")
    subprocess.run(["git", "-C", str(root), "add", "."], check=True)
    subprocess.run(["git", "-C", str(root), "commit", "-qm", "base"], check=True)
    edited = list(lines)
    edited[1] = "first change"
    edited[17] = "second change"
    target.write_text("\n".join(edited) + "\n", encoding="utf-8", newline="\n")
    monkeypatch.setattr(tf, "_project_root", lambda _session_id: root)
    from openprogram.interfaces.server.websocket_actions.turn_files import diff as turn_files_diff
    monkeypatch.setattr(turn_files_diff, "_staging_allowed", lambda _sid: True)
    return root, target


def _stage_hunks(diff):
    """Hunks as the Review pane sends them for staging."""
    hunks = []
    for line in diff.splitlines():
        match = re.match(r"^@@ -(\d+)(?:,\d+)? \+(\d+)", line)
        if match:
            hunks.append({"old_start": int(match.group(1)), "new_start": int(match.group(2)), "lines": []})
        elif hunks and line[:1] in " -+" and not line.startswith(("---", "+++")):
            hunks[-1]["lines"].append(line)
    return hunks


def _index_text(root, rel="tracked.py"):
    return subprocess.run(
        ["git", "-C", str(root), "show", f":{rel}"], check=True, capture_output=True, text=True,
    ).stdout


@pytest.mark.slow
def test_review_stage_and_unstage_one_hunk_through_the_index(store, tmp_path, monkeypatch):
    root, target = _stage_repo(tmp_path, monkeypatch)
    scope = tf._workspace_scope("session", segment="unstaged")
    assert scope["staging"] is True
    diff = tf._workspace_file_diff("session", str(target), scope["snapshot_id"])["diff"]
    first, second = _stage_hunks(diff)
    request = {
        "session_id": "session", "scope": "unstaged", "path": str(target),
        "snapshot_id": scope["snapshot_id"], "request_id": "r1", "idempotency_key": "k1",
    }

    ws = FakeWS()
    _run(tf.handle_review_stage(ws, {**request, "hunk": second}))
    data = ws.sent[0]["data"]
    assert data["action"] == "review_stage" and data["request_id"] == "r1"
    assert data["status"] == "ready", data
    index = _index_text(root).splitlines()
    assert index[17] == "second change" and index[1] == "line 2"
    # The working file is untouched.
    assert target.read_text(encoding="utf-8").splitlines()[1] == "first change"

    # The index moved, so the snapshot the client holds is stale.
    ws = FakeWS()
    _run(tf.handle_review_stage(ws, {**request, "hunk": first}))
    assert ws.sent[0]["data"]["error_code"] == "STALE_SNAPSHOT"

    # A hunk the index no longer matches is a conflict and changes nothing.
    fresh = tf._workspace_scope("session", segment="unstaged")["snapshot_id"]
    ws = FakeWS()
    _run(tf.handle_review_stage(ws, {**request, "snapshot_id": fresh, "hunk": second}))
    assert ws.sent[0]["data"]["status"] == "conflict"
    assert _index_text(root).splitlines()[1] == "line 2"

    # Unstage it again from the Staged scope.
    staged = tf._workspace_scope("session", segment="staged")
    staged_diff = tf._workspace_file_diff("session", str(target), staged["snapshot_id"])["diff"]
    (staged_hunk,) = _stage_hunks(staged_diff)
    ws = FakeWS()
    _run(tf.handle_review_stage(ws, {
        **request, "scope": "staged", "snapshot_id": staged["snapshot_id"], "hunk": staged_hunk,
    }))
    assert ws.sent[0]["data"]["status"] == "ready", ws.sent[0]["data"]
    assert _index_text(root).splitlines()[17] == "line 18"


@pytest.mark.slow
def test_review_stage_whole_files_and_refuses_where_staging_is_off(store, tmp_path, monkeypatch):
    root, target = _stage_repo(tmp_path, monkeypatch, "stage-file-repo")
    fresh = root / "fresh.py"
    fresh.write_text("new\n", encoding="utf-8")
    base = {"session_id": "session", "request_id": "r", "idempotency_key": "k"}
    for path in (target, fresh):
        ws = FakeWS()
        _run(tf.handle_review_stage(ws, {
            **base, "scope": "unstaged", "path": str(path),
            "snapshot_id": tf._workspace_scope("session", segment="unstaged")["snapshot_id"],
        }))
        assert ws.sent[0]["data"]["status"] == "ready", ws.sent[0]["data"]
    assert tf._workspace_scope("session", segment="unstaged")["files"] == []
    assert {row["rel"] for row in tf._workspace_scope("session", segment="staged")["files"]} == {
        "tracked.py", "fresh.py",
    }
    ws = FakeWS()
    _run(tf.handle_review_stage(ws, {
        **base, "scope": "staged", "path": str(fresh),
        "snapshot_id": tf._workspace_scope("session", segment="staged")["snapshot_id"],
    }))
    assert ws.sent[0]["data"]["status"] == "ready"
    assert {row["rel"] for row in tf._workspace_scope("session", segment="unstaged")["files"]} == {"fresh.py"}

    # A conversation in an SSH environment, or another scope, stages nothing.
    from openprogram.interfaces.server.websocket_actions.turn_files import diff as turn_files_diff
    monkeypatch.setattr(turn_files_diff, "_staging_allowed", lambda _sid: False)
    remote = tf._workspace_scope("session", segment="unstaged")
    assert remote["staging"] is False
    ws = FakeWS()
    _run(tf.handle_review_stage(ws, {
        **base, "scope": "unstaged", "path": str(fresh), "snapshot_id": remote["snapshot_id"],
    }))
    assert ws.sent[0]["data"]["error_code"] == "UNAVAILABLE"
    ws = FakeWS()
    _run(tf.handle_review_stage(ws, {
        **base, "scope": "turn", "path": str(fresh), "snapshot_id": remote["snapshot_id"],
    }))
    assert ws.sent[0]["data"]["error_code"] == "INVALID_REQUEST"


def test_review_agent_sends_the_scope_diff_and_returns_findings(store, tmp_path, monkeypatch):
    from openprogram.interfaces.server.websocket_actions.turn_files import agent_review

    root, target = _stage_repo(tmp_path, monkeypatch, "agent-review-repo")
    scope = tf._workspace_scope("session", segment="unstaged")
    seen = {}

    async def fake_review(session_id, context):
        seen["context"] = context
        return {"findings": [
            {"path": "tracked.py", "line": 18, "severity": "high", "body": "Wrong value."},
            {"path": "elsewhere.py", "line": 1, "severity": "low", "body": "Not in scope."},
            {"path": "tracked.py", "line": 2, "severity": "urgent", "body": "Bad severity."},
        ]}

    monkeypatch.setattr(agent_review, "run_agent_review", fake_review)
    ws = FakeWS()

    async def go():
        task = await tf.handle_review_agent(ws, {
            "session_id": "session", "scope": "unstaged",
            "snapshot_id": scope["snapshot_id"], "request_id": "r-agent",
        })
        await task

    _run(go())
    data = ws.sent[0]["data"]
    assert data["action"] == "review_agent" and data["request_id"] == "r-agent"
    assert data["findings"] == [
        {"path": "tracked.py", "line": 18, "severity": "high", "body": "Wrong value."},
    ]
    assert "File: tracked.py" in seen["context"] and "+second change" in seen["context"]


def test_review_agent_answer_waits_for_a_client_whose_socket_dropped(store, tmp_path, monkeypatch):
    from openprogram.interfaces.server.websocket_actions.turn_files import agent_review

    _stage_repo(tmp_path, monkeypatch, "agent-review-wait-repo")
    scope = tf._workspace_scope("session", segment="unstaged")
    state = {}

    async def slow_review(session_id, context):
        state["started"].set()
        await state["release"].wait()
        return {"findings": [{"path": "tracked.py", "line": 18, "severity": "low", "body": "Kept."}]}

    monkeypatch.setattr(agent_review, "run_agent_review", slow_review)

    class GoneWS(FakeWS):
        async def send_text(self, text):
            raise RuntimeError("socket closed")

    later = FakeWS()
    after = FakeWS()
    unknown = FakeWS()

    async def go():
        state["started"], state["release"] = asyncio.Event(), asyncio.Event()
        task = await tf.handle_review_agent(GoneWS(), {
            "session_id": "session", "scope": "unstaged", "review_id": "rev-wait",
            "snapshot_id": scope["snapshot_id"], "request_id": "r-agent",
        })
        await asyncio.wait_for(state["started"].wait(), 10)
        # Asked again while it runs: answered when it finishes.
        waiting = await tf.handle_review_agent_wait(later, {"review_id": "rev-wait", "request_id": "w1"})
        state["release"].set()
        await task
        await waiting
        # Asked again after it finished: answered at once from what was kept.
        await (await tf.handle_review_agent_wait(after, {"review_id": "rev-wait", "request_id": "w2"}))
        await (await tf.handle_review_agent_wait(unknown, {"review_id": "never", "request_id": "w3"}))

    _run(go())
    for ws, request_id in ((later, "w1"), (after, "w2")):
        data = ws.sent[0]["data"]
        assert data["request_id"] == request_id and data["status"] == "ready"
        assert data["findings"] == [{"path": "tracked.py", "line": 18, "severity": "low", "body": "Kept."}]
    assert unknown.sent[0]["data"]["error_code"] == "UNKNOWN_REVIEW"


def test_review_agent_cancel_stops_the_model_call_and_answers_nothing(store, tmp_path, monkeypatch):
    from openprogram.interfaces.server.websocket_actions.turn_files import agent_review

    _stage_repo(tmp_path, monkeypatch, "agent-review-cancel-repo")
    scope = tf._workspace_scope("session", segment="unstaged")
    state = {}

    async def slow_review(session_id, context):
        state["started"].set()
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            state["cancelled"] = True
            raise
        return {"findings": []}

    monkeypatch.setattr(agent_review, "run_agent_review", slow_review)
    ws = FakeWS()

    async def go():
        state["started"] = asyncio.Event()
        task = await tf.handle_review_agent(ws, {
            "session_id": "session", "scope": "unstaged", "review_id": "rev-1",
            "snapshot_id": scope["snapshot_id"], "request_id": "r-agent",
        })
        await asyncio.wait_for(state["started"].wait(), 10)
        await tf.handle_review_agent_cancel(ws, {"review_id": "rev-1"})
        with pytest.raises(asyncio.CancelledError):
            await task
        # Cancelling a review that already ended does nothing.
        await tf.handle_review_agent_cancel(ws, {"review_id": "rev-1"})

    _run(go())
    assert state.get("cancelled") is True
    assert ws.sent == []


def test_workspace_snapshot_stops_before_content_budget_overflow(store, tmp_path, monkeypatch):
    root = tmp_path / "bounded-content-repo"
    root.mkdir()
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    subprocess.run(["git", "-C", str(root), "config", "user.email", "t@example.com"], check=True)
    subprocess.run(["git", "-C", str(root), "config", "user.name", "T"], check=True)
    target = root / "tracked.py"
    target.write_text("base\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(root), "add", "."], check=True)
    subprocess.run(["git", "-C", str(root), "commit", "-qm", "base"], check=True)
    target.write_text("changed\n", encoding="utf-8")
    monkeypatch.setattr(tf, "_project_root", lambda _session_id: root)
    monkeypatch.setattr(tf, "_MAX_REVIEW_SNAPSHOT_BYTES", 10)

    result = tf._workspace_scope("session")

    assert result["status"] == "unavailable"
    assert result["error"] == "REVIEW_SNAPSHOT_LIMIT"
    assert result["files"] == []


def test_review_scope_rejects_raw_offset_cursor(store, tmp_path):
    session_id, msg_id = "s_raw_cursor", "u1_reply"
    _seed(store, session_id, msg_id)
    _git, index = store._open(session_id)
    index.nodes_by_id[msg_id].metadata = {
        **(index.nodes_by_id[msg_id].metadata or {}),
        "turn_files": {"version": 2, "files": [{
            "path": str(tmp_path / "one.py"), "rel": "one.py", "added": 1,
            "removed": 0, "diff_state": "available",
        }]},
    }
    ws = FakeWS()
    _run(tf.handle_review_scope(ws, {
        "session_id": session_id, "assistant_msg_id": msg_id,
        "scope": "turn", "cursor": "20", "limit": 20,
    }))
    assert ws.sent[0]["data"]["status"] == "error"
    assert ws.sent[0]["data"]["error"] == "cursor must be an opaque review token"


def test_review_scope_snapshot_stales_when_recovery_blob_changes(store, tmp_path):
    from openprogram.state.store.snapshot.checkpoint.paths import turn_backup_dir

    session_id, msg_id = "s_blob_snapshot", "u1_reply"
    _seed(store, session_id, msg_id)
    target = tmp_path / "blob.py"
    target.write_text("before\n", encoding="utf-8")
    journal = CheckpointStore(store._session_dir(session_id))
    journal.backup_before_edit(msg_id, str(target))
    target.write_text("after\n", encoding="utf-8")
    journal.commit_after_edit(msg_id, str(target), operation="edit")
    first = tf._turn_scope(session_id, msg_id)
    mutation = journal.list_mutations(msg_id)[0]
    blob = turn_backup_dir(store._session_dir(session_id), msg_id) / mutation["after"]["blob_ref"]
    blob.unlink()

    ws = FakeWS()
    _run(tf.handle_review_scope(ws, {
        "session_id": session_id, "assistant_msg_id": msg_id,
        "scope": "turn", "snapshot_id": first["snapshot_id"],
    }))
    assert ws.sent[0]["data"]["status"] == "stale"
    assert ws.sent[0]["data"]["error"] == "STALE_SNAPSHOT"


def test_review_scope_snapshot_ttl_invalidates_cursor(store, tmp_path, monkeypatch):
    session_id, msg_id = "s_ttl_snapshot", "u1_reply"
    _seed(store, session_id, msg_id)
    _git, index = store._open(session_id)
    index.nodes_by_id[msg_id].metadata = {
        **(index.nodes_by_id[msg_id].metadata or {}),
        "turn_files": {"version": 2, "files": [{
            "path": str(tmp_path / f"{number}.py"), "rel": f"{number}.py",
            "added": 1, "removed": 0,
        } for number in range(120)]},
    }
    first_ws = FakeWS()
    _run(tf.handle_review_scope(first_ws, {
        "session_id": session_id, "assistant_msg_id": msg_id,
        "scope": "turn", "cursor": "", "limit": 20,
    }))
    first = first_ws.sent[0]["data"]
    monkeypatch.setattr(tf, "_REVIEW_SNAPSHOT_TTL", 0)
    next_ws = FakeWS()
    _run(tf.handle_review_scope(next_ws, {
        "session_id": session_id, "assistant_msg_id": msg_id,
        "scope": "turn", "cursor": first["next_cursor"], "limit": 20,
        "snapshot_id": first["snapshot_id"],
    }))
    assert next_ws.sent[0]["data"]["status"] == "stale"
    assert next_ws.sent[0]["data"]["error"] == "STALE_SNAPSHOT"


def test_evicted_snapshot_cursor_is_stale_after_same_hash_rebuild(monkeypatch):
    tf._REVIEW_SNAPSHOTS.clear()
    tf._REVIEW_CURSORS.clear()
    tf._REVIEW_SNAPSHOT_EPOCHS.clear()
    monkeypatch.setattr(tf, "_MAX_REVIEW_SNAPSHOTS", 1)
    files = [
        {"path": "/one.py", "rel": "one.py", "added": 1, "removed": 0},
        {"path": "/two.py", "rel": "two.py", "added": 1, "removed": 0},
    ]
    first = tf._scope_payload("turn", "mutation_journal", files)
    first_page = tf._page_scope(first, "", 1)
    second = tf._scope_payload(
        "turn", "mutation_journal",
        [{"path": "/other.py", "rel": "other.py", "added": 1, "removed": 0}],
    )
    assert second["snapshot_id"] != first["snapshot_id"]
    rebuilt = tf._scope_payload("turn", "mutation_journal", files)
    stale = tf._page_scope(rebuilt, first_page["next_cursor"], 1, first["snapshot_id"])

    assert stale["status"] == "stale"
    assert stale["error"] == "STALE_SNAPSHOT"


def test_expired_snapshot_rebuild_advances_epoch_for_scope_and_diff(monkeypatch):
    now = [100.0]
    monkeypatch.setattr(turn_files_scope.time, "monotonic", lambda: now[0])
    tf._REVIEW_SNAPSHOTS.clear()
    tf._REVIEW_CURSORS.clear()
    tf._REVIEW_SNAPSHOT_EPOCHS.clear()
    monkeypatch.setattr(tf, "_REVIEW_SNAPSHOT_TTL", 5.0)
    files = [
        {"path": "/one.py", "rel": "one.py", "added": 1, "removed": 0},
        {"path": "/two.py", "rel": "two.py", "added": 1, "removed": 0},
    ]

    first = tf._scope_payload("turn", "mutation_journal", files)
    first_page = tf._page_scope({**first, "files": files}, "", 1)
    first_entry = tf._get_review_snapshot(first["snapshot_id"])
    member = {"path": "/one.py", "base": {"kind": "absent"}, "after": {"kind": "regular"}}
    diff_page = tf._bind_diff_page(
        {"diff": "", "diff_state": "available", "next_cursor": 200},
        "", first["snapshot_id"], "/one.py", member, 200, first_entry["epoch"],
    )
    old_diff_cursor = diff_page["next_cursor"]

    now[0] += 10
    rebuilt = tf._scope_payload("turn", "mutation_journal", files)
    rebuilt_entry = tf._get_review_snapshot(rebuilt["snapshot_id"])
    stale = tf._page_scope(rebuilt, first_page["next_cursor"], 1, first["snapshot_id"])
    valid_diff, _offset = tf._resolve_diff_cursor(
        old_diff_cursor, rebuilt["snapshot_id"], rebuilt_entry["epoch"],
        "/one.py", member, 200,
    )

    assert rebuilt["snapshot_id"] != first["snapshot_id"]
    assert int(rebuilt["snapshot_id"].rsplit(":", 1)[1]) > int(first["snapshot_id"].rsplit(":", 1)[1])
    assert stale["status"] == "stale"
    assert stale["error"] == "STALE_SNAPSHOT"
    assert not valid_diff


def test_expired_snapshot_id_rejects_no_cursor_diff_after_rebuild(store, tmp_path, monkeypatch):
    session_id, msg_id = "s_ttl_diff_instance", "u1_reply"
    _seed(store, session_id, msg_id)
    target = tmp_path / "tracked.py"
    _git, index = store._open(session_id)
    index.nodes_by_id[msg_id].metadata = {
        **(index.nodes_by_id[msg_id].metadata or {}),
        "turn_files": {"version": 2, "files": [{
            "path": str(target), "rel": "tracked.py", "added": 1,
            "removed": 0, "diff_state": "available",
        }]},
    }
    now = [100.0]
    monkeypatch.setattr(turn_files_scope.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(tf, "_REVIEW_SNAPSHOT_TTL", 5.0)
    first_ws = FakeWS()
    _run(tf.handle_review_scope(first_ws, {
        "session_id": session_id, "assistant_msg_id": msg_id,
        "scope": "turn", "cursor": "", "limit": 100,
    }))
    old_snapshot_id = first_ws.sent[0]["data"]["snapshot_id"]
    now[0] += 10
    rebuilt_ws = FakeWS()
    _run(tf.handle_review_scope(rebuilt_ws, {
        "session_id": session_id, "assistant_msg_id": msg_id,
        "scope": "turn", "cursor": "", "limit": 100,
    }))
    assert rebuilt_ws.sent[0]["data"]["snapshot_id"] != old_snapshot_id

    diff_ws = FakeWS()
    _run(tf.handle_review_file_diff(diff_ws, {
        "session_id": session_id, "assistant_msg_id": msg_id, "scope": "turn",
        "path": str(target), "snapshot_id": old_snapshot_id,
        "category": "All", "query": "", "sort": "path", "cursor": "",
    }))
    assert diff_ws.sent[0]["data"]["error"] == "STALE_SNAPSHOT"


def test_workspace_review_snapshot_detects_same_tree_new_head(store, tmp_path, monkeypatch):
    root = tmp_path / "same-tree-repo"
    root.mkdir()
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    subprocess.run(["git", "-C", str(root), "config", "user.email", "t@example.com"], check=True)
    subprocess.run(["git", "-C", str(root), "config", "user.name", "T"], check=True)
    target = root / "tracked.py"
    target.write_text("before\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(root), "add", "."], check=True)
    subprocess.run(["git", "-C", str(root), "commit", "-qm", "base"], check=True)
    target.write_text("after\n", encoding="utf-8")
    monkeypatch.setattr(tf, "_project_root", lambda _session_id: root)
    first = tf._workspace_scope("session")
    subprocess.run(["git", "-C", str(root), "commit", "--allow-empty", "-qm", "same-tree"], check=True)

    ws = FakeWS()
    _run(tf.handle_review_scope(ws, {
        "session_id": "session", "scope": "unstaged",
        "snapshot_id": first["snapshot_id"], "cursor": "", "limit": 100,
    }))
    assert ws.sent[0]["data"]["status"] == "stale"
    assert ws.sent[0]["data"]["error"] == "STALE_SNAPSHOT"


def test_review_diff_rejects_filter_mismatch_for_old_snapshot(store, tmp_path):
    session_id, msg_id = "s_diff_filter", "u1_reply"
    _seed(store, session_id, msg_id)
    _git, index = store._open(session_id)
    target = tmp_path / "tests" / "case.py"
    index.nodes_by_id[msg_id].metadata = {
        **(index.nodes_by_id[msg_id].metadata or {}),
        "turn_files": {"version": 2, "files": [{
            "path": str(target), "rel": "tests/case.py", "added": 1,
            "removed": 0, "diff_state": "available",
        }]},
    }
    scope = tf._turn_scope(session_id, msg_id, category="Tests")
    ws = FakeWS()
    _run(tf.handle_review_file_diff(ws, {
        "session_id": session_id, "assistant_msg_id": msg_id, "scope": "turn",
        "path": str(target), "category": "Docs", "query": "",
        "sort": "path", "snapshot_id": scope["snapshot_id"],
    }))
    assert ws.sent[0]["data"]["error"] == "STALE_SNAPSHOT"


def test_review_diff_uses_opaque_cursor_bound_to_snapshot_and_path(store, tmp_path):
    session_id, msg_id = "s_opaque_diff", "u1_reply"
    _seed(store, session_id, msg_id)
    target = tmp_path / "many.py"
    target.write_text("before\n", encoding="utf-8")
    journal = CheckpointStore(store._session_dir(session_id))
    journal.backup_before_edit(msg_id, str(target))
    target.write_text("x\n" * 500, encoding="utf-8")
    journal.commit_after_edit(msg_id, str(target), operation="edit")
    scope = tf._turn_scope(session_id, msg_id)

    first_ws = FakeWS()
    _run(tf.handle_review_file_diff(first_ws, {
        "session_id": session_id, "assistant_msg_id": msg_id, "scope": "turn",
        "path": str(target), "snapshot_id": scope["snapshot_id"],
        "category": "All", "query": "", "sort": "path",
    }))
    first = first_ws.sent[0]["data"]
    assert first["next_cursor"].startswith("rc_")

    second_ws = FakeWS()
    _run(tf.handle_review_file_diff(second_ws, {
        "session_id": session_id, "assistant_msg_id": msg_id, "scope": "turn",
        "path": str(target), "snapshot_id": scope["snapshot_id"],
        "category": "All", "query": "", "sort": "path",
        "cursor": first["next_cursor"],
    }))
    assert "error" not in second_ws.sent[0]["data"]
    assert second_ws.sent[0]["data"]["diff"]

    forged_ws = FakeWS()
    _run(tf.handle_review_file_diff(forged_ws, {
        "session_id": session_id, "assistant_msg_id": msg_id, "scope": "turn",
        "path": str(target), "snapshot_id": scope["snapshot_id"],
        "category": "All", "query": "", "sort": "path", "cursor": "20",
    }))
    assert forged_ws.sent[0]["data"]["error"] == "cursor must be an opaque review token"


def test_latest_file_turn_remains_undo_after_later_chat_only_reply(store, tmp_path):
    session_id = "s_latest_file"
    _seed(store, session_id, "a1")
    target = tmp_path / "latest.py"
    target.write_text("before\n", encoding="utf-8")
    journal = CheckpointStore(store._session_dir(session_id))
    journal.backup_before_edit("a1", str(target))
    target.write_text("after\n", encoding="utf-8")
    journal.commit_after_edit("a1", str(target), operation="edit")
    store.append_message(session_id, {
        "id": "u2", "role": "user", "content": "explain", "predecessor": "a1",
    })
    store.append_message(session_id, {
        "id": "a2", "role": "assistant", "content": "text only", "predecessor": "u2",
    })

    result = tf._history_eligibility(session_id, "a1")

    assert result["status"] == "ready"
    assert result["action"] == "undo"
    assert result["latest_file_turn_id"] == "a1"


def test_history_state_frame_names_operation_apart_from_ws_action(store, tmp_path, monkeypatch):
    from openprogram.interfaces.server import server as _server

    monkeypatch.setattr(_server, "_is_run_active", lambda _session_id: False)
    session_id, msg_id = "s_history_frame", "u1_reply"
    _seed(store, session_id, msg_id)
    target = tmp_path / "frame.py"
    target.write_text("before\n", encoding="utf-8")
    journal = CheckpointStore(store._session_dir(session_id))
    journal.backup_before_edit(msg_id, str(target))
    target.write_text("after\n", encoding="utf-8")
    journal.commit_after_edit(msg_id, str(target), operation="edit")

    ws = FakeWS()
    _run(tf.handle_turn_history_state(ws, {
        "session_id": session_id, "assistant_msg_id": msg_id,
    }))

    data = ws.sent[0]["data"]
    assert data["action"] == "turn_history_state"
    assert data["status"] == "ready"
    assert data["operation"] == "undo"


def test_history_action_hidden_when_current_digest_changed(store, tmp_path):
    session_id, msg_id = "s_history_conflict", "u1_reply"
    _seed(store, session_id, msg_id)
    target = tmp_path / "conflict.py"
    target.write_text("before\n", encoding="utf-8")
    journal = CheckpointStore(store._session_dir(session_id))
    journal.backup_before_edit(msg_id, str(target))
    target.write_text("after\n", encoding="utf-8")
    journal.commit_after_edit(msg_id, str(target), operation="edit")
    target.write_text("external\n", encoding="utf-8")

    result = tf._history_eligibility(session_id, msg_id)

    assert result["status"] == "blocked"
    assert result["action"] is None
    assert result["reason"] == "files_changed"
    assert result["conflicts"] == [str(target)]


def test_branch_net_stats_declines_large_repetitive_line_sets(store):
    from openprogram.state.store.snapshot.checkpoint.paths import turn_backup_dir

    session_id = "s_stats_budget"
    _seed(store, session_id, "a1")
    session_dir = store._session_dir(session_id)
    before_raw = b"x\n" * 5_000
    after_raw = b"y\n" * 5_000
    states = []
    for turn_id, name, raw in (
        ("a1", "before", before_raw),
        ("a2", "after", after_raw),
    ):
        directory = turn_backup_dir(session_dir, turn_id)
        directory.mkdir(parents=True, exist_ok=True)
        (directory / name).write_bytes(raw)
        states.append({
            "kind": "regular", "blob_ref": name, "size": len(raw),
            "digest": f"sha256:{hashlib.sha256(raw).hexdigest()}",
        })

    result = tf._net_stats(
        session_dir, "a1", states[0], "a2", states[1], [8 * 1024 * 1024],
    )

    assert result == (None, None, False, "timeout")


def test_turn_diff_rejects_symlinked_session_recovery_root(store, tmp_path):
    from openprogram.state.store.snapshot.checkpoint.paths import session_backup_root

    session_id = "s_symlink_recovery"
    _seed(store, session_id, "a1")
    session_dir = store._session_dir(session_id)
    external = tmp_path / "external-recovery"
    turn_dir = external / "a1"
    turn_dir.mkdir(parents=True)
    raw = b"outside\n"
    (turn_dir / "blob").write_bytes(raw)
    recovery_root = session_backup_root(session_dir)
    recovery_root.parent.mkdir(parents=True, exist_ok=True)
    recovery_root.symlink_to(external, target_is_directory=True)
    state = {
        "kind": "regular", "blob_ref": "blob", "size": len(raw),
        "digest": f"sha256:{hashlib.sha256(raw).hexdigest()}",
    }

    with pytest.raises(OSError):
        tf._state_bytes(session_dir, "a1", state)


# ------------------------------------------------------------ hunk revert

def test_reverse_hunk_matches_nearest_block_and_keeps_line_endings():
    from openprogram.interfaces.server.websocket_actions.turn_files.hunk import reverse_hunk

    text = "a\r\nX\r\nc\r\nd\r\nX\r\nc\r\n"
    # The diff names line 5; the identical block at line 2 is farther away.
    assert reverse_hunk(text, ["b", "c"], ["X", "c"], 5) == "a\r\nX\r\nc\r\nd\r\nb\r\nc\r\n"
    # Lines moved down since the diff was taken: still found, nearest first.
    assert reverse_hunk("0\n1\nnew\n", ["old"], ["new"], 1) == "0\n1\nold\n"
    # A last line without a newline keeps it missing.
    assert reverse_hunk("keep\nnew", ["old1", "old2"], ["new"], 2) == "keep\nold1\nold2"
    # Pure insertion of context-free lines reverts to nothing.
    assert reverse_hunk("a\nadded\nb\n", ["a", "b"], ["a", "added", "b"], 1) == "a\nb\n"
    assert reverse_hunk("a\nb\n", ["x"], ["gone"], 1) is None


def _hunks(diff: str) -> list[dict]:
    import re
    hunks = []
    for line in diff.splitlines():
        match = re.match(r"^@@ -\d+(?:,\d+)? \+(\d+)", line)
        if match:
            hunks.append({"new_start": int(match.group(1)), "old_lines": [], "new_lines": []})
        elif hunks and line[:1] in " -+":
            if line[:1] != "+":
                hunks[-1]["old_lines"].append(line[1:])
            if line[:1] != "-":
                hunks[-1]["new_lines"].append(line[1:])
    return hunks


def test_review_revert_hunk_restores_one_hunk_through_document_history(store, tmp_path, monkeypatch):
    import types
    from openprogram.state.store.project import project_store
    from openprogram.state.store.project.identity import capture_directory_identity

    root = tmp_path / "hunk-repo"
    root.mkdir()
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    subprocess.run(["git", "-C", str(root), "config", "user.email", "t@example.com"], check=True)
    subprocess.run(["git", "-C", str(root), "config", "user.name", "T"], check=True)
    target = root / "tracked.py"
    lines = [f"line {i}" for i in range(1, 21)]
    # newline="\n": a Windows text write would turn every line into a change.
    target.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")
    subprocess.run(["git", "-C", str(root), "add", "."], check=True)
    subprocess.run(["git", "-C", str(root), "commit", "-qm", "base"], check=True)
    edited = list(lines)
    edited[1] = "first change"
    edited[17] = "second change"
    target.write_text("\n".join(edited) + "\n", encoding="utf-8", newline="\n")
    monkeypatch.setattr(tf, "_project_root", lambda _session_id: root)
    project = types.SimpleNamespace(id="p1", path=str(root), **capture_directory_identity(root))
    monkeypatch.setattr(project_store, "project_for_session", lambda _sid: project)
    monkeypatch.setattr(project_store, "get_project", lambda pid: project if pid == "p1" else None)

    scope = tf._workspace_scope("session")
    diff = tf._workspace_file_diff("session", str(target), scope["snapshot_id"])["diff"]
    first, second = _hunks(diff)
    request = {
        "session_id": "session", "scope": "unstaged", "path": str(target),
        "snapshot_id": scope["snapshot_id"], "request_id": "r1", "idempotency_key": "k1",
    }

    ws = FakeWS()
    _run(tf.handle_review_revert_hunk(ws, {**request, "hunk": second}))
    data = ws.sent[0]["data"]
    assert data["action"] == "review_revert_hunk" and data["request_id"] == "r1"
    assert data["status"] == "ready", data
    restored = target.read_text(encoding="utf-8").splitlines()
    assert restored[1] == "first change" and restored[17] == "line 18"

    # The file changed, so the scope snapshot the client holds is stale.
    ws = FakeWS()
    _run(tf.handle_review_revert_hunk(ws, {**request, "hunk": first, "idempotency_key": "k2"}))
    assert ws.sent[0]["data"]["error_code"] == "STALE_SNAPSHOT"
    assert target.read_text(encoding="utf-8").splitlines()[1] == "first change"

    # With a fresh snapshot, a hunk that is no longer in the file is a conflict.
    fresh = tf._workspace_scope("session")["snapshot_id"]
    ws = FakeWS()
    _run(tf.handle_review_revert_hunk(ws, {**request, "snapshot_id": fresh, "hunk": second, "idempotency_key": "k3"}))
    assert ws.sent[0]["data"]["status"] == "conflict"
    ws = FakeWS()
    _run(tf.handle_review_revert_hunk(ws, {**request, "snapshot_id": fresh, "hunk": first, "idempotency_key": "k4"}))
    assert ws.sent[0]["data"]["status"] == "ready"
    assert target.read_text(encoding="utf-8") == "\n".join(lines) + "\n"


def _crlf_repo(tmp_path, monkeypatch, autocrlf):
    import types
    from openprogram.state.store.project import project_store
    from openprogram.state.store.project.identity import capture_directory_identity

    root = tmp_path / f"crlf-{autocrlf}"
    root.mkdir()
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    for key, value in (("user.email", "t@example.com"), ("user.name", "T"), ("core.autocrlf", autocrlf)):
        subprocess.run(["git", "-C", str(root), "config", key, value], check=True)
    target = root / "tracked.py"
    lines = [f"line {i}" for i in range(1, 21)]
    target.write_bytes(("\n".join(lines) + "\n").encode())
    subprocess.run(["git", "-C", str(root), "add", "."], check=True)
    subprocess.run(["git", "-C", str(root), "commit", "-qm", "base"], check=True)
    monkeypatch.setattr(tf, "_project_root", lambda _session_id: root)
    project = types.SimpleNamespace(id="p1", path=str(root), **capture_directory_identity(root))
    monkeypatch.setattr(project_store, "project_for_session", lambda _sid: project)
    monkeypatch.setattr(project_store, "get_project", lambda pid: project if pid == "p1" else None)
    return target, lines


def test_review_diff_of_a_crlf_checkout_shows_only_the_edited_lines(store, tmp_path, monkeypatch):
    # Windows checks an LF blob out with CRLF when core.autocrlf is true.
    target, lines = _crlf_repo(tmp_path, monkeypatch, "true")
    edited = list(lines)
    edited[1] = "first change"
    edited[17] = "second change"
    target.write_bytes(("\r\n".join(edited) + "\r\n").encode())

    scope = tf._workspace_scope("session")
    diff = tf._workspace_file_diff("session", str(target), scope["snapshot_id"])["diff"]
    first, second = _hunks(diff)
    assert first["old_lines"][1] == "line 2" and first["new_lines"][1] == "first change"
    assert "\r" not in diff

    ws = FakeWS()
    _run(tf.handle_review_revert_hunk(ws, {
        "session_id": "session", "scope": "unstaged", "path": str(target),
        "snapshot_id": scope["snapshot_id"], "request_id": "r1", "idempotency_key": "crlf-k1",
        "hunk": second,
    }))
    assert ws.sent[0]["data"]["status"] == "ready", ws.sent[0]["data"]
    # The working file keeps its CRLF line endings.
    restored = target.read_bytes().decode()
    assert restored.count("\r\n") == 20 and restored.split("\r\n")[17] == "line 18"


def test_review_diff_keeps_line_ending_changes_without_eol_conversion(store, tmp_path, monkeypatch):
    target, lines = _crlf_repo(tmp_path, monkeypatch, "false")
    target.write_bytes(("\r\n".join(lines) + "\r\n").encode())

    scope = tf._workspace_scope("session")
    diff = tf._workspace_file_diff("session", str(target), scope["snapshot_id"])["diff"]
    (hunk,) = _hunks(diff)
    assert len(hunk["new_lines"]) == 20


def test_review_revert_hunk_refuses_paths_outside_scope_and_active_runs(store, tmp_path, monkeypatch):
    from openprogram.interfaces.server import server as _server

    ws = FakeWS()
    _run(tf.handle_review_revert_hunk(ws, {
        "session_id": "s", "scope": "unstaged", "path": str(tmp_path / "x"),
        "snapshot_id": "nope", "hunk": {"new_start": 1, "old_lines": [], "new_lines": []},
    }))
    assert ws.sent[0]["data"]["status"] == "error"
    monkeypatch.setattr(_server, "_is_run_active", lambda _sid: True)
    ws = FakeWS()
    _run(tf.handle_review_revert_hunk(ws, {
        "session_id": "s", "scope": "unstaged", "path": str(tmp_path / "x"),
        "snapshot_id": "nope", "hunk": {"new_start": 1, "old_lines": [], "new_lines": []},
    }))
    assert ws.sent[0]["data"]["error_code"] == "RUN_ACTIVE"
