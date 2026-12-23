"""Tests for incremental SQLite FTS5 cross-session search index."""
from __future__ import annotations

import time
from pathlib import Path

import pytest

from openprogram.runtime.context.session_database import SessionDB
from openprogram.state.store.session.reading.index_refresh import refresh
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


def _statements(monkeypatch) -> list[str]:
    """Every statement run on a connection opened from now on."""
    import sqlite3

    run: list[str] = []
    connect = sqlite3.connect

    def traced(*args, **kwargs):
        conn = connect(*args, **kwargs)
        conn.set_trace_callback(run.append)
        return conn

    monkeypatch.setattr(sqlite3, "connect", traced)
    return run


def test_a_word_nobody_wrote_is_not_looked_for_by_reading_the_text(db: SessionDB, monkeypatch):
    db.create_session("s1", "main")
    _add(db, "s1", "m1", "user", "fermented doubanjiang sauce", 1.0)
    db.append_message("s1", {"id": "t1", "role": "tool", "function": "bash", "caller": "m1",
                             "content": "warehouse inventory listing", "timestamp": 2.0})
    db.search_messages("sauce")

    run = _statements(monkeypatch)
    assert db.search_messages("qzxjv") == []
    assert [h["id"] for h in db.search_messages("banji")] == ["m1"]
    # Tool output is found by whole words and their beginnings.
    assert [h["id"] for h in db.search_messages("invent")] == ["t1"]
    assert db.search_messages("ventory") == []
    assert run and not any("instr(" in sql for sql in run)

    # Too short for the index: only what was said is read.
    assert [h["id"] for h in db.search_messages("nj")] == ["m1"]
    assert [sql for sql in run if "instr(" in sql and "role <> 'tool'" not in sql] == []


def test_a_cancelled_search_stops_reading(db: SessionDB, monkeypatch):
    db.create_session("s1", "main")
    prev = None
    for i in range(50):
        _add(db, "s1", f"m{i}", "user", f"line {i}", float(i), prev)
        prev = f"m{i}"
    db.search_messages("line")
    run = _statements(monkeypatch)
    read = lambda: sum("SELECT content FROM messages_meta" in sql for sql in run)  # noqa: E731
    # A regex without literals has to read every row to find that none matches.
    assert db.search_messages(r"^\d{4}$") == []
    assert read() == 50
    run.clear()
    assert db.search_messages(r"^\d{4}$", cancelled=lambda: read() >= 5) == []
    assert read() < 10


def test_an_index_of_the_first_version_is_extended_in_place(tmp_path: Path, monkeypatch):
    import sqlite3

    root = tmp_path / "sessions.sqlite"
    db = SessionDB(root)
    db.create_session("s1", "main")
    _add(db, "s1", "m1", "user", "fermented doubanjiang", 1.0)
    assert db.search_messages("doubanjiang")
    index = db.get_search_index()
    index.close()
    with sqlite3.connect(index.db_path) as conn:
        conn.executescript("""
            DROP TRIGGER conversation_trigrams_ai; DROP TRIGGER conversation_trigrams_ad;
            DROP TABLE conversation_trigrams; DROP INDEX idx_messages_conversation;
            DROP INDEX idx_messages_digest; ALTER TABLE messages_meta DROP COLUMN digest;
            UPDATE index_meta SET value = '1' WHERE key = 'schema_version';
        """)
    conn.close()
    monkeypatch.setattr(type(index), "_reindex_one", lambda *a, **k: pytest.fail("the logs were read again"))
    assert [h["id"] for h in db.search_messages("banji")] == ["m1"]


def test_indexing_a_session_again_writes_only_what_changed(db: SessionDB):
    db.create_session("s1", "main")
    prev = None
    for i in range(30):
        _add(db, "s1", f"m{i}", "user" if i % 2 == 0 else "assistant", f"zircon {i}", float(i + 1), prev)
        prev = f"m{i}"
    assert len(db.search_messages("zircon")) == 30
    seen: set[int] = set()

    def written() -> tuple[int, int]:
        """Rows inserted and deleted since the last call; a rowid is never given twice."""
        nonlocal seen
        before = seen
        seen = {row[0] for row in db.get_search_index()._conn.execute("SELECT rowid FROM messages_meta")}
        return len(seen - before), len(before - seen)

    assert written() == (30, 0)
    # A streaming line that adds nothing searchable.
    db.update_stream_progress("s1", "m29", change={"stream_seq": 4}, quiet=True)
    assert len(db.search_messages("zircon")) == 30
    assert written() == (0, 0)

    _add(db, "s1", "m30", "user", "zircon at last", 40.0, "m29")
    assert db.search_messages("zircon")[0]["id"] == "m30"
    assert written() == (1, 0)

    db.update_node("s1", "m30", output="zircon rewritten")
    assert db.search_messages("rewritten")[0]["id"] == "m30"
    assert written() == (1, 1)

    db.delete_nodes("s1", ["m30"])
    assert len(db.search_messages("zircon")) == 30
    assert written() == (0, 1)
