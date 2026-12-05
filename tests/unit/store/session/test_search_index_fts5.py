"""Tests for incremental SQLite FTS5 cross-session search index."""
from __future__ import annotations

import time
from pathlib import Path

import pytest

from openprogram.runtime.context.session_database import SessionDB
from openprogram.state.store.session.reading.search_index import build_fts_query, tokenize_for_fts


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


def test_cjk_tokenization_and_query_builder():
    tok = tokenize_for_fts("如何用 麻婆豆腐 做菜 doubanjiang")
    assert "麻 婆 豆 腐" in tok
    expr, is_regex = build_fts_query("麻婆")
    assert not is_regex
    assert expr == '"麻 婆"'

    expr2, is_regex2 = build_fts_query("麻婆 douban")
    assert not is_regex2
    assert expr2 == '"麻 婆" "douban"*'

    expr3, is_regex3 = build_fts_query("zirc.*")
    assert expr3 is None and is_regex3 is True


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
    writer._save_index()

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
    # Populate 120 sessions x 5 messages = 600 rows (surpasses cold sync_budget=40 cleanly)
    for i in range(120):
        sid = f"sess-{i:03d}"
        db.create_session(sid, "main")
        prev = None
        for j in range(5):
            mid = f"msg-{i}-{j}"
            text = f"Conversation {i} note {j} 归档测试" if (i % 10 == 0 and j == 2) else f"Ordinary chat line {i}-{j}"
            _add(db, sid, mid, "user", text, float(i * 10 + j), prev)
            prev = mid

    # Backfill completely
    idx = db.get_search_index()
    while idx.backfill_batch(db, visible_extractor=lambda s, sid: s.get_messages(sid) and [
        {**r, "_search_text": str(r.get("content") or "")} for r in s.get_messages(sid) if r.get("content")
    ], batch_size=50) > 0:
        pass

    t0 = time.monotonic()
    page1 = db.search_messages("归档测试", limit=5, offset=0)
    elapsed_ms = (time.monotonic() - t0) * 1000
    page2 = db.search_messages("归档测试", limit=5, offset=5)
    assert len(page1) == 5
    assert len(page2) == 5
    assert set(h["id"] for h in page1).isdisjoint(set(h["id"] for h in page2))
    assert elapsed_ms < 250, f"warm FTS5 query took {elapsed_ms:.1f}ms"


def test_corrupt_and_locked_sqlite_falls_back_to_memory(tmp_path: Path, monkeypatch):
    from openprogram.state.store.session.reading.search_index import SessionSearchIndex

    db_file = tmp_path / "search_index.sqlite"
    db_file.write_bytes(b"not a sqlite database at all")

    idx = SessionSearchIndex(db_file)
    # Simulate Windows PermissionError keeping corrupt file on disk during unlink.
    monkeypatch.setattr(Path, "unlink", lambda self, missing_ok=False: (_ for _ in ()).throw(PermissionError("locked")))
    hits = idx.query_index(SessionDB(tmp_path / "sessions.sqlite"), "hello")
    assert hits == []
    idx.close()
