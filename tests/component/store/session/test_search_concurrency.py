"""Searches beside other work on the message search index."""
from __future__ import annotations

import threading
from pathlib import Path

from openprogram.runtime.context.session_database import SessionDB


def test_a_search_does_not_wait_for_a_session_being_indexed(tmp_path: Path):
    db = SessionDB(tmp_path / "sessions.sqlite")
    db.create_session("s1", "main")
    db.append_message("s1", {"id": "m1", "role": "user", "content": "zircon", "timestamp": 1.0})
    assert db.search_messages("zircon")
    found: list = []
    with db.get_search_index()._lock:  # As _reindex_one holds it while it writes.
        search = threading.Thread(target=lambda: found.extend(db.search_messages("zircon")), daemon=True)
        search.start()
        search.join(timeout=20)
        assert [h["id"] for h in found] == ["m1"]
