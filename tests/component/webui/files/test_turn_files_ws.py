"""Exact journal Review scopes, bounded diffs, Undo and Reapply."""
from __future__ import annotations

import asyncio
import hashlib
import json
import re
from pathlib import Path
import subprocess
import uuid

import pytest

from openprogram.state.store.session.session_store import SessionStore
from openprogram.state.store.snapshot.checkpoint import CheckpointStore
from openprogram.interfaces.server.websocket_actions import turn_files as tf
from openprogram.interfaces.server.websocket_actions.turn_files import scope as turn_files_scope
from tests.support.conversations import put_in_project
from tests.support.owner_client import OWNER_SCOPE


class FakeWS:
    """Collects the JSON frames a handler sends."""

    scope = OWNER_SCOPE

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


def _ask(handler, _ws=None, **cmd):
    """What the Review pane gets back for one request of the conversation "session"."""
    ws = _ws or FakeWS()
    _run(handler(ws, {"session_id": "session", "idempotency_key": uuid.uuid4().hex, **cmd}))
    return ws.sent[-1]["data"]


def _hunks(diff: str) -> list[dict]:
    """Hunks as the Review pane sends them (``reviewHunks``). Only a newline
    ends a line, and all that follows a ``@@`` header is its hunk's body."""
    hunks: list[dict] = []
    open_ends: list[set] = []
    for line in diff.split("\n"):
        match = re.match(r"^@@ -(\d+)(?:,\d+)? \+(\d+)", line)
        if match:
            hunks.append({"old_start": int(match.group(1)), "new_start": int(match.group(2)),
                          "lines": [], "old_lines": [], "new_lines": []})
            open_ends.append(set())
        elif hunks and line.startswith("\\"):
            open_ends[-1] |= {"+": {"new"}, "-": {"old"}, " ": {"old", "new"}}[hunks[-1]["lines"][-1][0]]
        elif hunks and line:
            hunks[-1]["lines"].append(line)
            if line[0] != "+":
                hunks[-1]["old_lines"].append(line[1:])
            if line[0] != "-":
                hunks[-1]["new_lines"].append(line[1:])
    for hunk, sides in zip(hunks, open_ends):
        if len(sides) == 1:
            hunk["final_newline"] = "added" if sides == {"old"} else "removed"
    return hunks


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
        msg_id, str(target), operation="edit", after=target.read_bytes(),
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
    from tests.support.claims import give_back, have

    # Only the branches whose line holds the turn have to be free: here the
    # selected one, which is running.
    assert have("busy", "typed")
    ws = FakeWS()
    _run(tf.handle_revert_turn(ws, {
        "session_id": "busy", "msg_id": "u1_reply",
    }))
    give_back("busy", "typed")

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
    journal.commit_after_edit(msg_id, str(target), operation="edit", after=target.read_bytes())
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
    store.merge_node_metadata(session_id, msg_id, {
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
    })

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
        journal.commit_after_edit(msg_id, str(target), operation="edit", after=target.read_bytes())
        targets.append(target)
    store.merge_node_metadata(session_id, msg_id, {
        "turn_files": {
            "version": 2, "file_count": 12, "added": 12, "removed": 12,
            "files": [{
                "path": str(target), "op": "modify", "added": 1, "removed": 1,
                "binary": False, "diff_state": "available",
                "recoverability": "exact", "unavailable_reason": None,
            } for target in targets[:3]],
        },
    })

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
    journal.commit_after_edit("a1", str(active), operation="edit", after=active.read_bytes())
    store.append_message(session_id, {
        "id": "u2", "role": "user", "content": "again", "predecessor": "a1",
    })
    store.append_message(session_id, {
        "id": "a2", "role": "assistant", "content": "done", "predecessor": "u2",
    })
    journal.backup_before_edit("a2", str(active))
    active.write_text("v2\n", encoding="utf-8")
    journal.commit_after_edit("a2", str(active), operation="edit", after=active.read_bytes())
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
    journal.commit_after_edit("fork-a", str(sibling), operation="edit", after=sibling.read_bytes())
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
    journal.commit_after_edit("a1", str(target), operation="edit", after=target.read_bytes())
    store.append_message(session_id, {
        "id": "u2", "role": "user", "content": "restore", "predecessor": "a1",
    })
    store.append_message(session_id, {
        "id": "a2", "role": "assistant", "content": "done", "predecessor": "u2",
    })
    journal.backup_before_edit("a2", str(target))
    target.write_text("a\n", encoding="utf-8")
    journal.commit_after_edit("a2", str(target), operation="edit", after=target.read_bytes())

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
    rows = [{
        "path": str(tmp_path / f"f{number}.py"), "op": "modify",
        "added": 1, "removed": 0, "binary": False,
        "diff_state": "available", "recoverability": "exact",
    } for number in range(10_000)]
    store.merge_node_metadata(session_id, msg_id, {
        "turn_files": {
            "version": 2, "files": rows, "file_count": 10_000,
            "added": 10_000, "removed": 0,
        },
    })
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


@pytest.mark.parametrize("scope", ["turn", "branch"])
def test_files_of_a_paired_computer_show_what_happened_to_them(store, scope):
    _seed(store, "session", "a1")
    journal = CheckpointStore(store._session_dir("session"))

    def write(turn_id, name, before, after):
        journal.record_external_mutation(
            turn_id, f"mesh://laptop/work/{name}", before_bytes=before, after_bytes=after,
            is_mesh=True, operation="edit",
        )

    write("a1", "added.py", None, b"one\ntwo\n")
    write("a1", "changed.py", b"one\ntwo\n", b"one\nTWO\n")
    write("a1", "removed.py", b"one\n", None)

    listed = _ask(tf.handle_review_scope, scope=scope, assistant_msg_id="a1")
    assert {row["rel"]: (row["op"], row["added"], row["removed"], row["diff_state"]) for row in listed["files"]} == {
        "added.py": ("add", 2, 0, "available"),
        "changed.py": ("modify", 1, 1, "available"),
        "removed.py": ("delete", 0, 1, "available"),
    }
    blocks = {}
    for row in listed["files"]:
        answer = _ask(tf.handle_review_file_diff, scope=scope, assistant_msg_id="a1", path=row["path"],
                      snapshot_id=listed["snapshot_id"])
        assert (answer["diff_state"], answer.get("error")) == ("available", None)
        (blocks[row["rel"]],) = [hunk["lines"] for hunk in _hunks(answer["diff"])]
    assert blocks == {
        "added.py": ["+one", "+two"], "changed.py": [" one", "-two", "+TWO"], "removed.py": ["-one"],
    }


def test_the_branch_follows_a_paired_computers_file_through_its_turns(store):
    _seed(store, "session", "a1")
    journal = CheckpointStore(store._session_dir("session"))
    for path, before, after in (("new.py", None, b"one\n"), ("back.py", b"old\n", b"new\n")):
        journal.record_external_mutation(
            "a1", f"mesh://laptop/work/{path}", before_bytes=before, after_bytes=after, is_mesh=True,
        )
    store.append_message("session", {"id": "u2", "role": "user", "content": "go on", "predecessor": "a1"})
    store.append_message("session", {"id": "a2", "role": "assistant", "content": "done", "predecessor": "u2"})
    for path, before, after in (("new.py", b"one\n", b"one\ntwo\n"), ("back.py", b"new\n", b"old\n")):
        journal.record_external_mutation(
            "a2", f"mesh://laptop/work/{path}", before_bytes=before, after_bytes=after, is_mesh=True,
        )

    listed = _ask(tf.handle_review_scope, scope="branch")
    # back.py ended as it began, so the branch did not change it.
    (row,) = listed["files"]
    assert (row["rel"], row["op"], row["added"], row["removed"]) == ("new.py", "add", 2, 0)
    assert (row["recoverability"], row["turn_ids"]) == ("exact", ["a1", "a2"])
    answer = _ask(tf.handle_review_file_diff, scope="branch", path=row["path"], snapshot_id=listed["snapshot_id"])
    assert [hunk["lines"] for hunk in _hunks(answer["diff"])] == [["+one", "+two"]]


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
    store.merge_node_metadata(session_id, msg_id, {
        "turn_files": {"version": 2, "files": rows, "file_count": len(rows)},
    })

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


def _use_as_project(tmp_path, monkeypatch, root):
    """A real project with the conversation "session" in it."""
    from openprogram.state.store.project import project_store

    monkeypatch.setattr("openprogram.state.paths.get_state_dir", lambda: tmp_path / "state")
    put_in_project("session", project_store.resolve_project(root).id)


def _stage_repo(tmp_path, monkeypatch, name="stage-repo", folder="."):
    """A project with two separate changes in tracked.py. ``folder`` is its place in the repository."""
    repository = tmp_path / name
    root = repository / folder
    root.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(repository)], check=True)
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
    # Where staging is allowed is for the code to find out.
    _use_as_project(tmp_path, monkeypatch, root)
    return root, target


def _index_bytes(root, rel):
    return subprocess.run(["git", "-C", str(root), "show", f":./{rel}"], check=True, capture_output=True).stdout


def _index_text(root, rel="tracked.py"):
    return _index_bytes(root, rel).decode("utf-8")


def _staged_names(root):
    names = subprocess.run(["git", "-C", str(root), "diff", "--cached", "--name-only", "-z", "--no-renames"],
                           check=True, capture_output=True).stdout
    return {name.decode("utf-8") for name in names.split(b"\0") if name}


def test_a_project_on_a_machine_is_never_staged_in_the_index_here(store, tmp_path, monkeypatch):
    from dataclasses import replace

    from openprogram.host import machines
    from openprogram.host.machines import here
    from openprogram.host.machines.remote import RemoteFS
    from openprogram.state.store.project import project_store

    root, target = _stage_repo(tmp_path, monkeypatch)
    scope = tf._workspace_scope("session", segment="unstaged")
    assert scope["staging"] is True
    diff = tf._workspace_file_diff("session", str(target), scope["snapshot_id"])["diff"]

    def stage_first_block():
        ws = FakeWS()
        _run(tf.handle_review_stage(ws, {
            "session_id": "session", "scope": "unstaged", "path": str(target), "snapshot_id": scope["snapshot_id"],
            "request_id": "r", "idempotency_key": "k", "hunk": _hunks(diff)[0],
        }))
        return ws.sent[0]["data"]["status"]

    assert stage_first_block() == "ready"
    index = _index_text(root)
    assert index.splitlines()[1] == "first change" and index.splitlines()[17] == "line 18"

    def down(self, *_args, **_kwargs):
        raise ConnectionError("no answer")

    # The same path on an SSH machine is another checkout; the index here is not its index.
    monkeypatch.setattr(RemoteFS, "run", down)
    config = tmp_path / "config.json"
    config.write_text("{}", encoding="utf-8")
    config.chmod(0o600)
    monkeypatch.setattr("openprogram.state.paths.get_config_path", lambda: config)
    monkeypatch.setattr("openprogram.state.user.config.get_config_path", lambda: config)
    monkeypatch.setattr(here, "_resolve", lambda name: set())
    monkeypatch.setattr(machines, "_remove_instances_later", lambda machine_id: None)
    machines.save_machine({"id": "devbox", "connection": {"kind": "ssh", "target": "me@devbox"}})
    project = project_store.project_for_session("session")
    project_store._upsert(replace(project, machine_id="devbox"))
    for configured in (True, False):
        if not configured:
            machines.delete_machine("devbox")
        # Its files may well be in a repository, only the machine does not answer or is gone.
        there = tf._workspace_scope("session", segment="unstaged")
        assert (there["status"], there["reason"]) == ("unavailable", "unreachable")
        assert stage_first_block() == "error"
    assert _index_text(root) == index


def _shown_block(before, after):
    """The one block the Review pane shows of a change, as it sends it back."""
    from openprogram.interfaces.server.websocket_actions.turn_files.diff import _render_workspace_content_diff

    (hunk,) = _hunks(_render_workspace_content_diff({"index": before, "worktree": after}, "f.txt")["diff"])
    return hunk


# Every way a change can meet a last line that has no newline.
_LAST_LINES = [
    pytest.param(b"one\ntwo\nthree", b"one\nTWO\nthree", id="kept without a newline"),
    pytest.param(b"one\ntwo\nthree", b"one\ntwo\nTHREE", id="changed without a newline"),
    pytest.param(b"one\ntwo\nthree", b"one\ntwo\nTHREE\n", id="changed and the newline added"),
    pytest.param(b"one\ntwo\nthree\n", b"one\ntwo\nTHREE", id="changed and the newline removed"),
    pytest.param(b"one\ntwo\nthree", b"one\ntwo\nthree\n", id="only the newline added"),
    pytest.param(b"one\ntwo\nthree\n", b"one\ntwo\nthree", id="only the newline removed"),
    pytest.param(b"one\ntwo\nthree", b"one\ntwo\nthree\nfour\n", id="a line added after it"),
    pytest.param(b"one\ntwo\nthree", b"one\ntwo\nthree\nfour", id="a line without a newline added after it"),
    pytest.param(b"one\ntwo\n", b"one\ntwo\nthree", id="added without a newline"),
    pytest.param(b"one\ntwo\nthree", b"one\ntwo\n", id="removed"),
    pytest.param(b"one\ntwo\nthree", b"", id="the file emptied"),
]


@pytest.mark.parametrize("before, after", [
    *_LAST_LINES,
    pytest.param(b"one\r\ntwo\r\n", b"one\r\nTWO\r\n", id="CRLF in the repository"),
    pytest.param(b"caf\xe9\ntwo\n", b"caf\xe9\nTWO\n", id="not UTF-8"),
    # A form feed is no end of a line, so it moves no line number below it.
    pytest.param(b"\x0c\n" * 6 + b"x\ny\nz\nsame\n" * 6,
                 b"\x0c\n" * 6 + b"x\ny\nz\nsame\n" * 3 + b"x\ny\nz\nCHANGED\n" + b"x\ny\nz\nsame\n" * 2,
                 id="one of several equal blocks below form feeds"),
])
def test_a_staged_block_reaches_the_index_as_the_file_has_it(tmp_path, before, after):
    from openprogram.interfaces.server.websocket_actions.turn_files.stage import stage_change

    for args in (("init", "-q"), ("config", "core.autocrlf", "false")):
        subprocess.run(["git", "-C", str(tmp_path), *args], check=True)
    (tmp_path / "f.txt").write_bytes(before)
    subprocess.run(["git", "-C", str(tmp_path), "add", "f.txt"], check=True)

    change = {"rel": "f.txt", "op": "modify"}, _shown_block(before, after), (before, after)
    assert stage_change(tmp_path, "unstaged", *change) == {"status": "ready"}
    assert _index_bytes(tmp_path, "f.txt") == after
    assert stage_change(tmp_path, "staged", *change) == {"status": "ready"}
    assert _index_bytes(tmp_path, "f.txt") == before


@pytest.mark.parametrize("before, after", [
    *_LAST_LINES,
    # Git and the pane end a line at a newline only; str.splitlines also at these.
    pytest.param("a\x0cb\u2028c\ntwo\n".encode(), "a\x0cb\u2028c\nTWO\n".encode(), id="a form feed in a line"),
    pytest.param(b"one\r\ntwo\r\n", b"one\r\nTWO\r\n", id="CRLF"),
    pytest.param(b"one\ntwo\r\nthree\n", b"one\ntwo\r\nTHREE\n", id="CRLF on some lines"),
    pytest.param(b"one\ntwo\n", b"one\r\ntwo\r\n", id="LF made CRLF"),
    pytest.param(b"one\r\ntwo\r\n", b"one\ntwo\n", id="CRLF made LF"),
    pytest.param(b"one\r\ntwo", b"one\r\ntwo\r\n", id="a CRLF added at the end"),
    pytest.param(b"one\r\ntwo\r\n", b"one\r\ntwo", id="the CRLF at the end removed"),
    pytest.param(b"one\ntwo\r", b"ONE\ntwo\r", id="a CR alone at the end"),
])
def test_a_reverted_block_leaves_the_file_as_it_was(before, after):
    from openprogram.interfaces.server.websocket_actions.turn_files.hunk import reverse_hunk

    hunk = _shown_block(before, after)
    assert reverse_hunk(
        after.decode(), hunk["old_lines"], hunk["new_lines"], hunk["new_start"], hunk.get("final_newline"),
    ) == before.decode()


@pytest.mark.parametrize("scope", ["turn", "branch", "unstaged", "staged"])
def test_every_scope_marks_a_last_line_without_a_newline(store, tmp_path, monkeypatch, scope):
    _seed(store, "session", "a1")
    root, target = _stage_repo(tmp_path, monkeypatch)
    target.write_bytes(b"one\ntwo\nthree")
    subprocess.run(["git", "-C", str(root), "commit", "-qam", "no newline at the end"], check=True)
    journal = CheckpointStore(store._session_dir("session"))
    journal.backup_before_edit("a1", str(target))
    target.write_bytes(b"one\ntwo\nTHREE")
    journal.commit_after_edit("a1", str(target), operation="edit", after=target.read_bytes())
    if scope == "staged":
        subprocess.run(["git", "-C", str(root), "add", "."], check=True)

    listed = _ask(tf.handle_review_scope, scope=scope, assistant_msg_id="a1")
    (row,) = listed["files"]
    diff = _ask(tf.handle_review_file_diff, scope=scope, assistant_msg_id="a1", path=row["path"],
                snapshot_id=listed["snapshot_id"])["diff"]
    assert diff.split("\n")[2:] == [
        "@@ -1,3 +1,3 @@", " one", " two",
        "-three", "\\ No newline at end of file",
        "+THREE", "\\ No newline at end of file", "",
    ]


def test_a_block_at_a_last_line_without_a_newline_is_staged_unstaged_and_reverted(store, tmp_path, monkeypatch):
    root, target = _stage_repo(tmp_path, monkeypatch)
    before, after = b"one\ntwo\nthree", b"one\ntwo\nTHREE\n"
    target.write_bytes(before)
    subprocess.run(["git", "-C", str(root), "commit", "-qam", "no newline at the end"], check=True)
    target.write_bytes(after)

    def act(handler, scope):
        """The scope's one block, sent back for ``handler``."""
        listed = _ask(tf.handle_review_scope, scope=scope)
        (row,) = listed["files"]
        assert (row["added"], row["removed"]) == (1, 1)
        shown = {"scope": scope, "path": row["path"], "snapshot_id": listed["snapshot_id"]}
        (hunk,) = _hunks(_ask(tf.handle_review_file_diff, **shown)["diff"])
        answer = _ask(handler, **shown, hunk=hunk)
        assert answer["status"] == "ready", answer

    act(tf.handle_review_stage, "unstaged")
    assert _index_bytes(root, "tracked.py") == after
    act(tf.handle_review_stage, "staged")
    assert _index_bytes(root, "tracked.py") == before
    act(tf.handle_review_revert_hunk, "unstaged")
    assert target.read_bytes() == before


def test_staging_changes_only_the_file_it_names(store, tmp_path, monkeypatch):
    from openprogram.interfaces.server.websocket_actions.turn_files.stage import stage_change

    root, _target = _stage_repo(tmp_path, monkeypatch)

    def change(segment, rel):
        (row,) = [row for row in tf._workspace_scope("session", segment=segment)["files"] if row["rel"] == rel]
        assert stage_change(root, segment, row, None, (None, None)) == {"status": "ready"}
        return _staged_names(root)

    # To Git, [id].tsx is also a pattern: i.tsx or d.tsx.
    for name in ("[id].tsx", "i.tsx"):
        (root / name).write_text("new\n", encoding="utf-8", newline="\n")
    assert change("unstaged", "[id].tsx") == {"[id].tsx"}
    assert change("staged", "[id].tsx") == set()

    # A copy leaves the index without the file it was copied from.
    subprocess.run(["git", "-C", str(root), "config", "status.renames", "copies"], check=True)
    (root / "copy.py").write_text(_index_text(root), encoding="utf-8", newline="\n")
    subprocess.run(["git", "-C", str(root), "add", "copy.py", "tracked.py"], check=True)
    assert change("staged", "copy.py") == {"tracked.py"}


def test_a_file_git_rewrites_on_add_is_staged_whole(tmp_path):
    """``git apply`` runs no clean filter, so a block would put in what the filter keeps out."""
    from openprogram.interfaces.server.websocket_actions.turn_files.stage import stage_change

    before, after = b"one\ntwo\n", b"one\nTWO\nsecret\n"
    for args in (("init", "-q"), ("config", "filter.strip.clean", "sed /secret/d")):
        subprocess.run(["git", "-C", str(tmp_path), *args], check=True)
    (tmp_path / ".gitattributes").write_text("f.txt filter=strip\n", encoding="utf-8")
    (tmp_path / "f.txt").write_bytes(before)
    subprocess.run(["git", "-C", str(tmp_path), "add", "f.txt"], check=True)
    (tmp_path / "f.txt").write_bytes(after)

    member = {"rel": "f.txt", "op": "modify"}
    result = stage_change(tmp_path, "unstaged", member, _shown_block(before, after), (before, after))
    assert (result["error_code"], result["error"]) == ("INVALID_REQUEST", "stage the whole file instead")
    assert _index_bytes(tmp_path, "f.txt") == before
    assert stage_change(tmp_path, "unstaged", member, None, (None, None)) == {"status": "ready"}
    assert _index_bytes(tmp_path, "f.txt") == b"one\nTWO\n"


def _commit_all(folder, message):
    subprocess.run(["git", "-C", str(folder), "add", "--all"], check=True)
    subprocess.run(["git", "-C", str(folder), "-c", "user.email=t@example.com", "-c", "user.name=T",
                    "commit", "-qm", message], check=True)
    return subprocess.run(["git", "-C", str(folder), "rev-parse", "HEAD"],
                          check=True, capture_output=True, text=True).stdout.strip()


def test_a_changed_submodule_is_listed_beside_the_other_files(store, tmp_path, monkeypatch):
    root, _target = _stage_repo(tmp_path, monkeypatch)
    library = tmp_path / "library"
    library.mkdir()
    subprocess.run(["git", "init", "-q", str(library)], check=True)
    (library / "code.c").write_text("one\n", encoding="utf-8")
    recorded = _commit_all(library, "one")
    subprocess.run(["git", "-C", str(root), "-c", "protocol.file.allow=always",
                    "submodule", "--quiet", "add", str(library), "vendor"], check=True)
    subprocess.run(["git", "-C", str(root), "commit", "-qm", "add a submodule"], check=True)

    def rows(scope):
        listed = _ask(tf.handle_review_scope, scope=scope)
        assert listed["status"] == "ready", listed
        return listed["snapshot_id"], {row["rel"]: row for row in listed["files"]}

    def indexed():
        entry = subprocess.run(["git", "-C", str(root), "ls-files", "--stage", "vendor"],
                               check=True, capture_output=True, text=True).stdout
        return entry.split()[1]

    (root / "vendor" / "code.c").write_text("two\n", encoding="utf-8")
    _commit_all(root / "vendor", "two")
    earlier, files = rows("unstaged")
    assert set(files) == {"tracked.py", "vendor"}
    assert (files["tracked.py"]["op"], files["tracked.py"]["diff_state"]) == ("modify", "available")
    assert (files["vendor"]["op"], files["vendor"]["diff_state"]) == ("modify", "submodule")
    vendor = {"path": files["vendor"]["path"]}
    answer = _ask(tf.handle_review_file_diff, scope="unstaged", snapshot_id=earlier, **vendor)
    assert (answer["diff"], answer["diff_state"], answer.get("error")) == ("", "submodule", None)

    # Another commit inside it is another change than the one on screen.
    (root / "vendor" / "code.c").write_text("three\n", encoding="utf-8")
    checked_out = _commit_all(root / "vendor", "three")
    stage = {"scope": "unstaged", **vendor}
    assert _ask(tf.handle_review_stage, snapshot_id=earlier, **stage)["error_code"] == "STALE_SNAPSHOT"
    assert indexed() == recorded
    assert _ask(tf.handle_review_stage, snapshot_id=rows("unstaged")[0], **stage)["status"] == "ready"
    assert indexed() == checked_out

    assert set(rows("unstaged")[1]) == {"tracked.py"}
    snapshot, files = rows("staged")
    assert {rel: (row["op"], row["diff_state"]) for rel, row in files.items()} == {"vendor": ("modify", "submodule")}
    answer = _ask(tf.handle_review_file_diff, scope="staged", snapshot_id=snapshot, **vendor)
    assert (answer["diff"], answer["diff_state"], answer.get("error")) == ("", "submodule", None)
    assert _ask(tf.handle_review_stage, scope="staged", snapshot_id=snapshot, **vendor)["status"] == "ready"
    assert indexed() == recorded

    # Taken out of the index, it is a removed submodule and a folder Git does not track.
    subprocess.run(["git", "-C", str(root), "rm", "-q", "--cached", "vendor"], check=True)
    assert {rel: (row["op"], row["diff_state"]) for rel, row in rows("staged")[1].items()} == {
        "vendor": ("delete", "submodule"),
    }
    assert set(rows("unstaged")[1]) == {"tracked.py", "vendor/"}


def test_a_project_inside_its_repository_shows_and_stages_its_own_folder(store, tmp_path, monkeypatch):
    project, target = _stage_repo(tmp_path, monkeypatch, "monorepo", folder="pkg/my app")
    repository = tmp_path / "monorepo"
    committed = _index_bytes(project, "tracked.py")
    # The same name and the same change at the top, where a patch for "tracked.py" would go.
    (repository / "tracked.py").write_bytes(committed)
    (project / "moved.py").write_text("to be moved\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repository), "add", "tracked.py", str(project / "moved.py")], check=True)
    subprocess.run(["git", "-C", str(repository), "commit", "-qm", "the top"], check=True)
    (repository / "tracked.py").write_bytes(target.read_bytes())
    (repository / "outside.py").write_text("new\n", encoding="utf-8")
    (project / "new.py").write_text("new\n", encoding="utf-8")

    def rows(scope):
        listed = _ask(tf.handle_review_scope, scope=scope)
        assert listed["status"] == "ready", listed
        return listed["snapshot_id"], {row["rel"]: row for row in listed["files"]}

    def act(handler, scope, rel="tracked.py", block=None):
        snapshot, files = rows(scope)
        shown = {"scope": scope, "path": files[rel]["path"], "snapshot_id": snapshot}
        if block is not None:
            shown["hunk"] = _hunks(_ask(tf.handle_review_file_diff, **shown)["diff"])[block]
        answer = _ask(handler, **shown)
        assert answer["status"] == "ready", answer

    files = rows("unstaged")[1]
    assert {rel: (row["path"], row["op"], row["added"], row["removed"]) for rel, row in files.items()} == {
        "new.py": (str(project / "new.py"), "add", 1, 0),
        "tracked.py": (str(target), "modify", 2, 2),
    }

    act(tf.handle_review_stage, "unstaged", block=0)
    index = _index_bytes(project, "tracked.py").decode().splitlines()
    assert (index[1], index[17]) == ("first change", "line 18")
    assert _staged_names(repository) == {"pkg/my app/tracked.py"}
    act(tf.handle_review_stage, "staged", block=0)
    assert _index_bytes(project, "tracked.py") == committed

    for rel in ("tracked.py", "new.py"):
        act(tf.handle_review_stage, "unstaged", rel)
    assert _staged_names(repository) == {"pkg/my app/tracked.py", "pkg/my app/new.py"}
    for rel in ("tracked.py", "new.py"):
        act(tf.handle_review_stage, "staged", rel)
    assert _staged_names(repository) == set()

    act(tf.handle_review_revert_hunk, "unstaged", block=1)
    restored = target.read_text(encoding="utf-8").splitlines()
    assert (restored[1], restored[17]) == ("first change", "line 18")

    # A rename names its old path inside the project too, and is unstaged with it.
    subprocess.run(["git", "-C", str(project), "mv", "moved.py", "renamed.py"], check=True)
    files = rows("staged")[1]
    assert {rel: (row["op"], row["old_rel"]) for rel, row in files.items()} == {"renamed.py": ("rename", "moved.py")}
    act(tf.handle_review_stage, "staged", "renamed.py")
    assert _staged_names(repository) == set()


def _limited_ws():
    """The connection of an API key that may chat and no more."""
    ws = FakeWS()
    ws.scope = {"state": {"authority": {
        "speaker_kind": "api_key", "authority_tier": "paired", "scopes": ["chat:read", "chat:write"],
    }}}
    return ws


def _beside_the_project(store, tmp_path, monkeypatch):
    """The conversation works in its project, which has the change mine.py,
    and in "library" beside it, which has the two of ``_stage_repo``."""
    from openprogram.runtime.conversation.session_settings.session_config import save_session_run_config

    _seed(store, "session", "a1")
    folder, target = _stage_repo(tmp_path, monkeypatch, "library")
    project = tmp_path / "project"
    project.mkdir()
    subprocess.run(["git", "init", "-q", str(project)], check=True)
    (project / "mine.py").write_text("mine\n", encoding="utf-8")
    _use_as_project(tmp_path, monkeypatch, project)
    save_session_run_config("session", additional_working_dirs=[str(folder)])
    return folder, target


def test_a_folder_beside_the_project_is_reviewed_like_the_project(store, tmp_path, monkeypatch):
    from openprogram.interfaces.server.websocket_actions.turn_files import agent_review
    from openprogram.interfaces.server.websocket_actions.turn_files.history import _review_agent

    folder, target = _beside_the_project(store, tmp_path, monkeypatch)
    assert [row["rel"] for row in _ask(tf.handle_review_scope, scope="unstaged")["files"]] == ["mine.py"]

    def shown(scope):
        listed = _ask(tf.handle_review_scope, scope=scope, folder=str(folder))
        assert (listed["status"], listed["folder"], listed["staging"]) == ("ready", str(folder), True), listed
        assert [(row["path"], row["rel"]) for row in listed["files"]] == [(str(target), "tracked.py")]
        request = {"scope": scope, "folder": str(folder), "path": str(target), "snapshot_id": listed["snapshot_id"]}
        diff = _ask(tf.handle_review_file_diff, **request)
        assert diff["folder"] == str(folder)
        return request, _hunks(diff["diff"])

    request, blocks = shown("unstaged")
    # What was listed for one folder opens nothing in another.
    assert _ask(tf.handle_review_file_diff, **{**request, "folder": ""})["error_code"] == "STALE_SNAPSHOT"

    async def review(_session_id, _context):
        return {"findings": [{"path": "tracked.py", "line": 2, "severity": "low", "body": "Why?"}]}

    monkeypatch.setattr(agent_review, "run_agent_review", review)
    assert [finding["path"] for finding in _ask(_review_agent, **request)["findings"]] == ["tracked.py"]

    assert _ask(tf.handle_review_stage, **request, hunk=blocks[0])["status"] == "ready"
    index = _index_text(folder).splitlines()
    assert (index[1], index[17]) == ("first change", "line 18")
    request, blocks = shown("staged")
    assert _ask(tf.handle_review_stage, **request, hunk=blocks[0])["status"] == "ready"
    assert _staged_names(folder) == set()

    request, blocks = shown("unstaged")
    assert _ask(tf.handle_review_revert_hunk, **request, hunk=blocks[1])["status"] == "ready"
    restored = target.read_text(encoding="utf-8").splitlines()
    assert (restored[1], restored[17]) == ("first change", "line 18")


def test_only_the_folders_of_the_conversation_are_reviewed(store, tmp_path, monkeypatch):
    from openprogram.runtime.conversation.session_settings.session_config import save_session_run_config

    folder, target = _beside_the_project(store, tmp_path, monkeypatch)
    before = target.read_bytes()
    named = {"scope": "unstaged", "folder": str(folder)}
    listed = _ask(tf.handle_review_scope, **named)
    shown = {**named, "path": str(target), "snapshot_id": listed["snapshot_id"]}
    block = _hunks(_ask(tf.handle_review_file_diff, **shown)["diff"])[0]

    def refused(ws=None, **named):
        listed = _ask(tf.handle_review_scope, ws, **named)
        assert (listed["status"], listed["reason"], listed["source"], listed["files"]) == (
            "unavailable", "no_folder", "git", [],
        ), listed
        for handler in (tf.handle_review_file_diff, tf.handle_review_stage, tf.handle_review_revert_hunk):
            answer = _ask(handler, ws, **{**shown, **named}, hunk=block)
            assert (answer["status"], answer.get("diff", "")) in {("stale", ""), ("error", "")}, answer

    for other in (folder.parent, folder / "inner"):
        refused(scope="unstaged", folder=str(other))

    # A limited key can bring a list of folders with its message. It sees the
    # project, as before, and no folder the list names.
    limited = _limited_ws()
    assert _ask(tf.handle_review_scope, limited, scope="unstaged")["status"] == "ready"
    refused(limited, **named)

    save_session_run_config("session", additional_working_dirs=[])
    refused(**named)
    assert target.read_bytes() == before and _staged_names(folder) == set()


def test_a_folder_beside_a_project_on_another_machine_is_not_looked_for_here(store, tmp_path, monkeypatch):
    from openprogram.state.store.project import project_store

    folder, _target = _beside_the_project(store, tmp_path, monkeypatch)
    monkeypatch.setattr(project_store, "folder_is_here", lambda project: project.name != "project")
    listed = _ask(tf.handle_review_scope, scope="unstaged", folder=str(folder))
    assert (listed["status"], listed["reason"]) == ("unavailable", "unreachable")


def test_a_folder_outside_any_repository_is_not_one(store, tmp_path, monkeypatch):
    root = tmp_path / "plain"
    root.mkdir()
    _use_as_project(tmp_path, monkeypatch, root)
    scope = _ask(tf.handle_review_scope, scope="unstaged")
    assert (scope["status"], scope["reason"]) == ("unavailable", "no_repository")
    root.rename(tmp_path / "moved")
    scope = _ask(tf.handle_review_scope, scope="unstaged")
    assert (scope["status"], scope["reason"]) == ("unavailable", "no_folder")


def test_a_repository_git_refuses_is_named_as_that(store, tmp_path, monkeypatch):
    root, _target = _stage_repo(tmp_path, monkeypatch)
    # A HEAD that names no commit of this repository: git status fails.
    (root / ".git" / "HEAD").write_text("1" * 40 + "\n", encoding="utf-8")
    scope = _ask(tf.handle_review_scope, scope="unstaged")
    assert (scope["status"], scope["reason"]) == ("unavailable", "git_refused")


def test_a_listing_that_ran_out_of_time_has_no_reason_to_give(store, tmp_path, monkeypatch):
    from openprogram.interfaces.server.websocket_actions.turn_files import diff as turn_files_diff

    _stage_repo(tmp_path, monkeypatch)
    git = turn_files_diff._git_output
    monkeypatch.setattr(turn_files_diff, "_git_output", lambda root, *_args: git(
        root, "-c", "alias.late=!sleep 1", "late", timeout=0.05,
    ))
    scope = _ask(tf.handle_review_scope, scope="unstaged")
    assert (scope["status"], scope["reason"]) == ("unavailable", None)


def test_one_change_among_very_many_files_is_listed(store, tmp_path, monkeypatch):
    root, _target = _stage_repo(tmp_path, monkeypatch)

    def git(*args, **kwargs):
        return subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True, text=True, **kwargs).stdout

    def git_bytes(*args, payload: bytes):
        subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True, input=payload)

    git("config", "core.longpaths", "true")
    # 10 MB of names. The files are not in the working tree, as in a sparse checkout.
    blob = git("rev-parse", "HEAD:tracked.py").strip()
    names = [f"{i % 40}/{'n' * 200}{i:06}" for i in range(40_000)]
    git_bytes("update-index", "--index-info", payload="".join(f"100644 {blob}\t{name}\n" for name in names).encode("utf-8"))
    git("commit", "-qm", "many")
    git_bytes("update-index", "-z", "--skip-worktree", "--stdin", payload="\0".join(names).encode("utf-8"))
    for scope in ("unstaged", "staged"):
        listed = tf._workspace_scope("session", segment=scope)
        assert (listed["status"], [row["rel"] for row in listed["files"]]) == ("ready", ["tracked.py"]), listed
        git("add", "tracked.py")


def test_a_repository_without_a_commit_is_listed_and_staged(store, tmp_path, monkeypatch):
    root = tmp_path / "new-repo"
    root.mkdir()
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    (root / "staged.py").write_bytes(b"one\ntwo\n")
    subprocess.run(["git", "-C", str(root), "add", "."], check=True)
    (root / "staged.py").write_bytes(b"one\nTWO\n")
    (root / "new.py").write_bytes(b"new\n")
    _use_as_project(tmp_path, monkeypatch, root)

    def rows(scope):
        listed = _ask(tf.handle_review_scope, scope=scope)
        assert listed["status"] == "ready", listed
        return listed["snapshot_id"], {
            row["rel"]: (row["op"], row["added"], row["removed"]) for row in listed["files"]
        }

    def act(scope, rel, block=None):
        shown = {"scope": scope, "path": str(root / rel), "snapshot_id": rows(scope)[0]}
        if block is not None:
            shown["hunk"] = _hunks(_ask(tf.handle_review_file_diff, **shown)["diff"])[block]
        answer = _ask(tf.handle_review_stage, **shown)
        assert answer["status"] == "ready", answer

    assert rows("unstaged")[1] == {"staged.py": ("modify", 1, 1), "new.py": ("add", 1, 0)}
    assert rows("staged")[1] == {"staged.py": ("add", 2, 0)}
    act("unstaged", "staged.py", block=0)
    assert _index_bytes(root, "staged.py") == b"one\nTWO\n"
    act("unstaged", "new.py")
    assert rows("staged")[1] == {"staged.py": ("add", 2, 0), "new.py": ("add", 1, 0)}
    act("staged", "new.py")
    act("staged", "staged.py")
    assert rows("staged")[1] == {}
    assert rows("unstaged")[1] == {"staged.py": ("add", 2, 0), "new.py": ("add", 1, 0)}
    _commit_all(root, "first")
    assert rows("staged")[1] == rows("unstaged")[1] == {}


def test_a_later_page_goes_on_where_the_last_one_ended():
    from openprogram.interfaces.server.websocket_actions.turn_files.diff import _render_workspace_content_diff

    def pages(before, after):
        content = {"index": before.encode(), "worktree": after.encode()}
        first = _render_workspace_content_diff(content, "query.sql")
        return first, _render_workspace_content_diff(content, "query.sql", first["next_cursor"])

    # In a diff, a removed "-- note" and an added "++ note" begin like file headers.
    first, second = pages(
        "".join(f"-- note {n}\n" for n in range(1, 151)), "".join(f"++ note {n}\n" for n in range(1, 151)),
    )
    assert first["diff"].splitlines()[-1] == "+++ note 47"
    # All 150 old lines were on the first page, and 47 of the new ones.
    assert second["diff"].splitlines()[:2] == ["@@ -150,0 +48,103 @@", "+++ note 48"]
    assert (first["continued"], second["continued"]) == (False, True)

    # A new file has no old lines on any page.
    _first, second = pages("", "".join(f"line {n}\n" for n in range(1, 301)))
    assert second["diff"].splitlines()[:2] == ["@@ -0,0 +198,103 @@", "+line 198"]

    # A page that begins with a block of its own shows it whole.
    same = "".join(f"same {n}\n" for n in range(1, 21))
    first, second = pages(same + "old\n", "new\n" * 194 + same + "NEW\n")
    assert second["diff"].splitlines()[0] == "@@ -18,4 +212,4 @@"
    assert second["continued"] is False


@pytest.mark.slow
def test_review_stage_and_unstage_one_hunk_through_the_index(store, tmp_path, monkeypatch):
    root, target = _stage_repo(tmp_path, monkeypatch)
    scope = tf._workspace_scope("session", segment="unstaged")
    assert scope["staging"] is True
    diff = tf._workspace_file_diff("session", str(target), scope["snapshot_id"])["diff"]
    first, second = _hunks(diff)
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
    (staged_hunk,) = _hunks(staged_diff)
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

    # Where the scope says staging is off, and in another scope, nothing is staged.
    from openprogram.interfaces.server.websocket_actions.turn_files import diff as turn_files_diff
    monkeypatch.setattr(turn_files_diff, "_staging_allowed", lambda *_: False)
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
    assert result["reason"] == "too_many_changes"
    assert result["files"] == []


def test_review_scope_rejects_raw_offset_cursor(store, tmp_path):
    session_id, msg_id = "s_raw_cursor", "u1_reply"
    _seed(store, session_id, msg_id)
    store.merge_node_metadata(session_id, msg_id, {
        "turn_files": {"version": 2, "files": [{
            "path": str(tmp_path / "one.py"), "rel": "one.py", "added": 1,
            "removed": 0, "diff_state": "available",
        }]},
    })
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
    journal.commit_after_edit(msg_id, str(target), operation="edit", after=target.read_bytes())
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
    store.merge_node_metadata(session_id, msg_id, {
        "turn_files": {"version": 2, "files": [{
            "path": str(tmp_path / f"{number}.py"), "rel": f"{number}.py",
            "added": 1, "removed": 0,
        } for number in range(120)]},
    })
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
    store.merge_node_metadata(session_id, msg_id, {
        "turn_files": {"version": 2, "files": [{
            "path": str(target), "rel": "tracked.py", "added": 1,
            "removed": 0, "diff_state": "available",
        }]},
    })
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
    target = tmp_path / "tests" / "case.py"
    store.merge_node_metadata(session_id, msg_id, {
        "turn_files": {"version": 2, "files": [{
            "path": str(target), "rel": "tests/case.py", "added": 1,
            "removed": 0, "diff_state": "available",
        }]},
    })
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
    journal.commit_after_edit(msg_id, str(target), operation="edit", after=target.read_bytes())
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
    journal.commit_after_edit("a1", str(target), operation="edit", after=target.read_bytes())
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
    journal.commit_after_edit(msg_id, str(target), operation="edit", after=target.read_bytes())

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
    journal.commit_after_edit(msg_id, str(target), operation="edit", after=target.read_bytes())
    target.write_text("external\n", encoding="utf-8")

    result = tf._history_eligibility(session_id, msg_id)

    assert result["status"] == "blocked"
    assert result["action"] is None
    assert result["reason"] == "files_changed"
    assert result["conflicts"] == [str(target)]


def test_history_state_says_that_undo_leaves_what_a_command_changed(store, tmp_path):
    session_id, msg_id = "s_history_command", "a1"
    _seed(store, session_id, msg_id)
    target = tmp_path / "part.py"
    target.write_text("before\n", encoding="utf-8")
    journal = CheckpointStore(store._session_dir(session_id))
    journal.backup_before_edit(msg_id, str(target))
    target.write_text("after\n", encoding="utf-8")
    journal.commit_after_edit(msg_id, str(target), operation="bash", after=target.read_bytes())

    result = tf._history_eligibility(session_id, msg_id)

    assert result["action"] is None
    assert result["reason"] == "changed_by_command"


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
    # Where Git converts line ends the pane shows the file's lines without
    # their CR; the old side can have one. The file gets one CR a line.
    assert reverse_hunk("a\r\nb\r\n", ["a\r", "x\r"], ["a", "b"], 1) == "a\r\nx\r\n"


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


@pytest.mark.parametrize("scope", ["turn", "branch", "unstaged"])
def test_a_block_of_a_file_with_crlf_is_reverted_in_every_scope(store, tmp_path, monkeypatch, scope):
    _seed(store, "session", "a1")
    root, target = _stage_repo(tmp_path, monkeypatch)
    before, after = b"one\r\ntwo\r\n", b"one\r\nTWO\r\n"
    # Git keeps these line ends, so the pane shows them in Unstaged too.
    subprocess.run(["git", "-C", str(root), "config", "core.autocrlf", "false"], check=True)
    target.write_bytes(before)
    subprocess.run(["git", "-C", str(root), "commit", "-qam", "CRLF"], check=True)
    journal = CheckpointStore(store._session_dir("session"))
    journal.backup_before_edit("a1", str(target))
    target.write_bytes(after)
    journal.commit_after_edit("a1", str(target), operation="edit", after=target.read_bytes())

    listed = _ask(tf.handle_review_scope, scope=scope, assistant_msg_id="a1")
    (row,) = listed["files"]
    shown = {"scope": scope, "assistant_msg_id": "a1", "path": row["path"], "snapshot_id": listed["snapshot_id"]}
    (hunk,) = _hunks(_ask(tf.handle_review_file_diff, **shown)["diff"])
    answer = _ask(tf.handle_review_revert_hunk, **shown, hunk=hunk)
    assert answer["status"] == "ready", answer
    assert target.read_bytes() == before


@pytest.mark.parametrize("scope", ["turn", "branch", "unstaged"])
def test_a_block_beside_the_project_is_reverted_through_the_project_that_holds_it(store, tmp_path, monkeypatch, scope):
    from openprogram.state.store.document_history import DocumentHistory
    from openprogram.state.store.project import project_store

    folder, target = _beside_the_project(store, tmp_path, monkeypatch)
    after = target.read_bytes()
    # The lines are what changes, not the line ends a checkout gives them on Windows.
    subprocess.run(["git", "-C", str(folder), "config", "core.autocrlf", "false"], check=True)
    subprocess.run(["git", "-C", str(folder), "checkout", "-q", "tracked.py"], check=True)
    journal = CheckpointStore(store._session_dir("session"))
    journal.backup_before_edit("a1", str(target))
    target.write_bytes(after)
    journal.commit_after_edit("a1", str(target), operation="edit", after=target.read_bytes())
    # Every folder of the person is in their home folder, and that is a project too.
    project_store._upsert(project_store.Project(
        id=project_store.DEFAULT_PROJECT_ID, name="home", path=str(tmp_path), is_default=True,
    ))

    def revert(line, ws=None):
        """Revert the block with ``line``; the answer, and whether the file has the old line."""
        named = {"scope": scope, "assistant_msg_id": "a1"}
        if scope == "unstaged":
            named["folder"] = str(folder)
        listed = _ask(tf.handle_review_scope, **named)
        (row,) = listed["files"]
        shown = {**named, "path": row["path"], "snapshot_id": listed["snapshot_id"]}
        blocks = _hunks(_ask(tf.handle_review_file_diff, **shown)["diff"])
        (block,) = [block for block in blocks if f"line {line}" in block["old_lines"] and f"line {line}" not in block["new_lines"]]
        answer = _ask(tf.handle_review_revert_hunk, ws, **shown, hunk=block)
        return answer, target.read_text(encoding="utf-8").splitlines()[line - 1] == f"line {line}"

    def reverts(project_id, rel):
        entries = DocumentHistory().list(project_id, rel)["entries"]
        return sum(entry.get("editor_id") == "review-hunk" for entry in entries)

    if scope != "unstaged":
        answer, back = revert(2, _limited_ws())
        assert (answer["error_code"], back) == ("OUTSIDE_PROJECT", False)

    # The file's history is where the Files panel looks for it: in its own project.
    library = next(project for project in project_store.list_projects() if project.name == "library")
    in_home = (project_store.DEFAULT_PROJECT_ID, "library/tracked.py")
    earlier = reverts(*in_home)  # of the other scopes' runs: the history outlives a test
    answer, back = revert(2)
    assert (answer["status"], back) == ("ready", True), answer
    assert (reverts(library.id, "tracked.py"), reverts(*in_home)) == (1, earlier)

    from openprogram.state.store.project import registry
    with registry.changing():
        registry.remove(library.id)
    answer, back = revert(18)
    assert (answer["status"], back) == ("ready", True), answer
    assert reverts(*in_home) == earlier + 1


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


@pytest.mark.parametrize("before, hunk, after", [
    ("a\nb\nc\n", {"old_lines": ["x", "y"], "new_lines": ["b"], "new_start": 2}, "a\nx\ny\nc\n"),
    ("a\nb\nc\n", {"old_lines": [], "new_lines": ["b"], "new_start": 2}, "a\nc\n"),
    ("a\nc\n", {"old_lines": ["b"], "new_lines": [], "new_start": 1}, "a\nb\nc\n"),
    ("a\r\nb\r\n", {"old_lines": ["x"], "new_lines": ["b"], "new_start": 2}, "a\r\nx\r\n"),
    ("a\nb\n", {"old_lines": ["b"], "new_lines": ["b"], "new_start": 2, "final_newline": "added"}, "a\nb"),
    ("a\nb", {"old_lines": ["b"], "new_lines": ["b"], "new_start": 2, "final_newline": "removed"}, "a\nb\n"),
])
def test_a_reverted_hunk_can_be_taken_back(store, tmp_path, monkeypatch, before, hunk, after):
    from types import SimpleNamespace

    from openprogram.interfaces.server.websocket_actions.turn_files.hunk import revert_review_hunk
    from openprogram.state.store.project import project_store
    from openprogram.state.store.project.identity import capture_directory_identity

    root = tmp_path / "taken-back"
    root.mkdir()
    file = root / "code.py"
    file.write_bytes(before.encode())
    project = SimpleNamespace(id=tmp_path.name, path=str(root), **capture_directory_identity(root))
    monkeypatch.setattr(project_store, "project_for_session", lambda _session: project)
    monkeypatch.setattr(project_store, "get_project", lambda pid: project if pid == project.id else None)
    done = revert_review_hunk("s1", str(file), hunk, f"{tmp_path.name}-k1")
    assert done["status"] == "ready" and file.read_bytes().decode() == after
    changed = {**done["undo"], "text_digest": "0" * 64}
    assert revert_review_hunk("s1", str(file), changed, f"{tmp_path.name}-k2")["status"] == "conflict", "the file is another one now"
    assert revert_review_hunk("s1", str(file), done["undo"], f"{tmp_path.name}-k3")["status"] == "ready"
    assert file.read_bytes().decode() == before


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


def test_history_eligibility_short_circuits_newest_first_and_preserves_semantics(store, tmp_path, monkeypatch):
    session_id = "s_short_circuit"
    _seed(store, session_id, "a1")
    journal = CheckpointStore(store._session_dir(session_id))

    f_early = tmp_path / "early.py"
    f_early.write_text("v0\n", encoding="utf-8")
    journal.backup_before_edit("a1", str(f_early))
    f_early.write_text("v1\n", encoding="utf-8")
    journal.commit_after_edit("a1", str(f_early), operation="edit", after=f_early.read_bytes())

    prev = "a1"
    for idx in range(2, 26):
        uid, aid = f"u{idx}", f"a{idx}"
        store.append_message(session_id, {"id": uid, "role": "user", "content": f"q {idx}", "predecessor": prev})
        store.append_message(session_id, {"id": aid, "role": "assistant", "content": f"r {idx}", "predecessor": uid})
        prev = aid

    # Record a file edit on a23 (leaving chat-only turns a24 and a25 after it).
    f_late = tmp_path / "late.py"
    f_late.write_text("before\n", encoding="utf-8")
    journal.backup_before_edit("a23", str(f_late))
    f_late.write_text("after\n", encoding="utf-8")
    journal.commit_after_edit("a23", str(f_late), operation="edit", after=f_late.read_bytes())

    # Fork an inactive branch off a1.
    store.append_message(session_id, {"id": "u_side", "role": "user", "content": "side", "predecessor": "a1"})
    store.append_message(session_id, {"id": "a_side", "role": "assistant", "content": "side", "predecessor": "u_side"})
    store.set_head(session_id, "a25")

    manifest_calls: list[str] = []
    orig_manifest = turn_files_scope._manifest_mutations

    def _counted_manifest(session_dir, turn_id):
        manifest_calls.append(turn_id)
        return orig_manifest(session_dir, turn_id)

    monkeypatch.setattr(turn_files_scope, "_manifest_mutations", _counted_manifest)

    # Checking older turn a1 finds latest_file_turn=a23 and stops immediately (never scans a22..a1).
    res_old = tf._history_eligibility(session_id, "a1")
    assert res_old["status"] == "ready"
    assert res_old["action"] == "revert"
    assert res_old["latest_file_turn_id"] == "a23"
    assert manifest_calls == ["a25", "a24", "a23"]

    # Checking latest file turn a23 returns "undo" with the same bounded scan.
    manifest_calls.clear()
    res_latest = tf._history_eligibility(session_id, "a23")
    assert res_latest["status"] == "ready"
    assert res_latest["action"] == "undo"
    assert res_latest["latest_file_turn_id"] == "a23"
    assert manifest_calls == ["a25", "a24", "a23"]

    # Inactive branch fails closed with 0 _manifest_mutations calls.
    manifest_calls.clear()
    res_inactive = tf._history_eligibility(session_id, "a_side")
    assert res_inactive["status"] == "blocked"
    assert res_inactive["reason"] == "inactive_branch"
    assert manifest_calls == []

    # When the newest turn carries turn_files.file_count metadata, 0 _manifest_mutations calls are needed.
    store.merge_node_metadata(session_id, "a25", {"turn_files": {"file_count": 1}})
    manifest_calls.clear()
    res_meta = tf._history_eligibility(session_id, "a23")
    assert res_meta["status"] == "ready"
    assert res_meta["action"] == "revert"
    assert res_meta["latest_file_turn_id"] == "a25"
    assert manifest_calls == []
