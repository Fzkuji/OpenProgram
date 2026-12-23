"""What the search over all conversations finds, asked through the store."""
from __future__ import annotations

import time
from pathlib import Path

import pytest

from openprogram.runtime.context.session_database import SessionDB
from openprogram.state.store.session.reading.index_refresh import refresh


@pytest.fixture
def db(tmp_path: Path) -> SessionDB:
    return SessionDB(tmp_path / "sessions.sqlite")


def _add(db: SessionDB, sid: str, mid: str, role: str, content: str, ts: float, pred: str | None = None) -> None:
    db.append_message(sid, {
        "id": mid,
        "role": role,
        "content": content,
        "timestamp": ts,
        "predecessor": pred,
    })


def test_cjk_latin_regex_and_midword_substrings(db: SessionDB):
    db.create_session("s1", "main")
    _add(db, "s1", "m1", "user", "正宗麻婆豆腐需要郫县豆瓣酱 doubanjiang 和花椒", 10.0, None)
    _add(db, "s1", "m2", "assistant", "对，麻香扑鼻还有麻辣烫不同的风味", 20.0, "m1")

    # Single-char and contiguous CJK substring matches via FTS5
    assert [h["id"] for h in db.search_messages("麻婆")] == ["m1"]
    assert [h["id"] for h in db.search_messages("麻")] == ["m2", "m1"]
    assert [h["id"] for h in db.search_messages("豆瓣酱")] == ["m1"]

    # Latin prefix & mid-word substring & regex fallback
    assert [h["id"] for h in db.search_messages("douban")] == ["m1"]
    assert [h["id"] for h in db.search_messages("banji")] == ["m1"]
    assert [h["id"] for h in db.search_messages(r"douban.{5}") ] == ["m1"]


def test_incremental_updates_deletes_and_external_fingerprint(tmp_path: Path):
    store_root = tmp_path / "sessions.sqlite"
    writer = SessionDB(store_root)

    writer.create_session("s1", "main")
    _add(writer, "s1", "m1", "user", "initial keyword omega", 1.0, None)

    reader = SessionDB(store_root)
    assert [h["id"] for h in reader.search_messages("omega")] == ["m1"]

    # Second writer process/instance mutates disk -> reader fingerprint detects it
    _add(writer, "s1", "m2", "assistant", "updated keyword delta", 2.0, "m1")
    assert [h["id"] for h in reader.search_messages("delta")] == ["m2"]

    # Node deletion updates FTS5
    writer.delete_nodes("s1", ["m2"])
    assert reader.search_messages("delta") == []

    # Session deletion cleans SQLite index
    writer.delete_session("s1")
    assert reader.search_messages("omega") == []


def test_warm_fts5_scale_and_pagination(db: SessionDB):
    # Populate 120 sessions x 5 messages = 600 rows
    for i in range(120):
        sid = f"sess-{i:03d}"
        db.create_session(sid, "main")
        prev = None
        for j in range(5):
            mid = f"msg-{i}-{j}"
            text = f"Conversation {i} note {j} 归档测试" if (i % 10 == 0 and j == 2) else f"Ordinary chat line {i}-{j}"
            _add(db, sid, mid, "user", text, float(i * 10 + j), prev)
            prev = mid

    assert refresh(db, [f"sess-{i:03d}" for i in range(120)]) == {"left": [], "unread": {}}

    t0 = time.monotonic()
    page1 = db.search_messages("归档测试", limit=5, offset=0)
    elapsed_ms = (time.monotonic() - t0) * 1000
    page2 = db.search_messages("归档测试", limit=5, offset=5)
    assert len(page1) == 5
    assert len(page2) == 5
    assert set(h["id"] for h in page1).isdisjoint(set(h["id"] for h in page2))
    assert elapsed_ms < 250, f"warm FTS5 query took {elapsed_ms:.1f}ms"
