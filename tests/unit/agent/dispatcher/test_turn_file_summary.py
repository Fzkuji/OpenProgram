"""The summary of changed files a finished turn leaves on its reply (``finalize.persist_turn_file_summary``)."""
from __future__ import annotations

from pathlib import Path

import pytest

from openprogram.runtime.conversation.turn_runtime.finalize import persist_turn_file_summary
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
