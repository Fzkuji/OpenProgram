"""Rich checkpoint diff stats returned by list_rewind_points and POST /api/chat/rewind_points."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path

from openprogram.interfaces.server.routes import chat_branches
from openprogram.runtime.conversation.rewinds.rewind import list_rewind_points
from openprogram.state.store.session.session_store import SessionStore
from openprogram.state.store.snapshot.checkpoint import CheckpointStore


def _record_edit(store: SessionStore, sid: str, reply_id: str, path: Path, content: str | None) -> None:
    journal = CheckpointStore(store._session_dir(sid))
    path.parent.mkdir(parents=True, exist_ok=True)
    journal.backup_before_edit(reply_id, str(path))
    if content is None:
        path.unlink()
    else:
        path.write_text(content, encoding="utf-8")
    journal.commit_after_edit(
        reply_id,
        str(path),
        operation="edit",
        after=None if content is None else path.read_bytes(),
    )


def _seed_session(tmp_path: Path, monkeypatch) -> tuple[SessionStore, str, Path]:
    monkeypatch.setattr("openprogram.state.paths.get_state_dir", lambda: tmp_path / "state")
    store = SessionStore(tmp_path / "sessions")
    monkeypatch.setattr(
        "openprogram.state.store.session.session_store.shared._default_store",
        store,
        raising=False,
    )
    sid = "sess-stats"
    store.create_session(sid, "main", title="Stats check")
    work = tmp_path / "work"
    work.mkdir(parents=True)

    f_mod = work / "app.py"
    f_del = work / "legacy.py"
    f_mod.write_text("line1\nline2\nline3\n", encoding="utf-8")
    f_del.write_text("old1\nold2\n", encoding="utf-8")

    # Turn 1: modifies app.py (+2 -1) and creates new.py (+3 -0)
    store.append_message(sid, {"id": "u1", "role": "user", "content": "Refactor app", "predecessor": None})
    store.append_message(sid, {"id": "a1", "role": "assistant", "content": "Refactored", "predecessor": "u1"})
    _record_edit(store, sid, "a1", f_mod, "line1\nupdated2\nadded3\nline3\n")
    _record_edit(store, sid, "a1", work / "new.py", "a\nb\nc\n")

    # Turn 2: chat-only turn (no file edits)
    store.append_message(sid, {"id": "u2", "role": "user", "content": "Explain why", "predecessor": "a1"})
    store.append_message(sid, {"id": "a2", "role": "assistant", "content": "Because...", "predecessor": "u2"})

    # Turn 3: deletes legacy.py (+0 -2)
    store.append_message(sid, {"id": "u3", "role": "user", "content": "Drop legacy", "predecessor": "a2"})
    store.append_message(sid, {"id": "a3", "role": "assistant", "content": "Dropped", "predecessor": "u3"})
    _record_edit(store, sid, "a3", f_del, None)

    store.set_head(sid, "a3")
    return store, sid, work


def test_list_rewind_points_includes_per_turn_file_count_diff_stats_and_timestamp(tmp_path, monkeypatch):
    _store, sid, work = _seed_session(tmp_path, monkeypatch)
    points = {p["msg_id"]: p for p in list_rewind_points(sid, None)}

    assert set(points) == {"u1", "u2", "u3"}

    p1 = points["u1"]
    assert p1["assistant_msg_id"] == "a1"
    assert p1["file_count"] == 2
    assert set(p1["files_affected"]) == {str(work / "app.py"), str(work / "new.py")}
    assert p1["additions"] == 5
    assert p1["deletions"] == 1
    assert isinstance(p1["created_at"], (int, float)) and p1["created_at"] > 0

    p2 = points["u2"]
    assert p2["assistant_msg_id"] == "a2"
    assert p2["file_count"] == 0
    assert p2["files_affected"] == []
    assert p2["additions"] == 0
    assert p2["deletions"] == 0

    p3 = points["u3"]
    assert p3["assistant_msg_id"] == "a3"
    assert p3["file_count"] == 1
    assert p3["files_affected"] == [str(work / "legacy.py")]
    assert p3["additions"] == 0
    assert p3["deletions"] == 2


def test_post_chat_rewind_points_route_exposes_rich_stats(tmp_path, monkeypatch):
    _store, sid, _work = _seed_session(tmp_path, monkeypatch)
    monkeypatch.setattr("openprogram.interfaces.server.server._is_run_active", lambda _sid: False)

    response = asyncio.run(chat_branches.post_chat_rewind_points(None, {"session_id": sid}))
    assert response.status_code == 200
    payload = json.loads(response.body.decode("utf-8"))
    assert payload["session_id"] == sid
    by_id = {p["msg_id"]: p for p in payload["points"]}
    assert by_id["u1"]["file_count"] == 2
    assert by_id["u1"]["additions"] == 5
    assert by_id["u1"]["deletions"] == 1
    assert by_id["u1"]["created_at"] > 0
    assert by_id["u1"]["assistant_msg_id"] == "a1"
    assert by_id["u2"]["file_count"] == 0
    assert by_id["u3"]["deletions"] == 2
