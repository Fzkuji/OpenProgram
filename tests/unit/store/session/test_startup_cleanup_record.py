"""The startup cleanup judges each session once, not once per start."""
from __future__ import annotations

import json

from openprogram.state.store.session.session_store import SessionStore


def _old(store, session_id):
    store._update_index_entry(session_id, created_at=1.0)
    store._save_index()


def test_a_session_found_with_its_log_is_not_looked_at_again(tmp_path, monkeypatch):
    root = tmp_path / "store"
    store = SessionStore(root)
    try:
        store.create_session("s_logged", "main", title="Logged")
        _old(store, "s_logged")
    finally:
        store.close()

    looked = []
    original = SessionStore._session_dir

    def counting(self, session_id):
        looked.append(session_id)
        return original(self, session_id)

    monkeypatch.setattr(SessionStore, "_session_dir", counting)
    SessionStore(root).close()  # the first start after the session aged looks at it
    assert "s_logged" in looked
    record = json.loads((root / "startup-cleanup.json").read_text(encoding="utf-8"))
    assert record == {"version": 1, "logged": ["s_logged"]}

    looked.clear()
    SessionStore(root).close()
    assert "s_logged" not in looked


def test_a_record_of_another_version_is_judged_again(tmp_path):
    root = tmp_path / "store"
    store = SessionStore(root)
    try:
        store.create_session("s_logged", "main", title="Logged")
        _old(store, "s_logged")
    finally:
        store.close()
    (root / "startup-cleanup.json").write_text(json.dumps({"version": 0, "logged": ["gone"]}), encoding="utf-8")
    SessionStore(root).close()
    assert json.loads((root / "startup-cleanup.json").read_text(encoding="utf-8"))["logged"] == ["s_logged"]
