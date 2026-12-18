"""The conversation index database: schema, migrations, batched writes, watermarks, damage."""
from __future__ import annotations

import sqlite3
from pathlib import Path

from openprogram.state.store.session import conversation_index as ci
from openprogram.state.store.session.files.session_log import encode_record, read_appended


def _record(ts: int, kind: str, data: dict) -> dict:
    return {"ts": ts, "type": kind, "data": data}


def _logged(conversation: str, record: dict, offset: int = 0) -> ci.LoggedRecord:
    return ci.LoggedRecord(conversation, "main.jsonl", offset, 10, record)


def test_new_database_has_current_schema_in_wal(tmp_path: Path) -> None:
    connection = ci.open_index(tmp_path / ci.INDEX_FILENAME)
    assert connection.execute("PRAGMA user_version").fetchone()[0] == ci.SCHEMA_VERSION
    assert connection.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    assert {"conversations", "records", "log_watermarks"} <= tables
    assert ci.migrate(connection) == ci.SCHEMA_VERSION  # idempotent


def test_damaged_file_is_moved_aside_and_recreated(tmp_path: Path) -> None:
    path = tmp_path / ci.INDEX_FILENAME
    path.write_bytes(b"not a database" * 100)
    connection = ci.open_index(path)
    assert connection.execute("PRAGMA user_version").fetchone()[0] == ci.SCHEMA_VERSION
    assert any(name.name.startswith(f"{ci.INDEX_FILENAME}.damaged-") for name in tmp_path.iterdir())


def test_newer_schema_is_moved_aside(tmp_path: Path) -> None:
    path = tmp_path / ci.INDEX_FILENAME
    raw = sqlite3.connect(path)
    raw.execute(f"PRAGMA user_version = {ci.SCHEMA_VERSION + 5}")
    raw.close()
    connection = ci.open_index(path)
    assert connection.execute("PRAGMA user_version").fetchone()[0] == ci.SCHEMA_VERSION


def test_records_and_meta_become_rows(tmp_path: Path) -> None:
    connection = ci.open_index(tmp_path / ci.INDEX_FILENAME)
    items = [
        _logged("c1", _record(1, "meta.patch", {"set": {
            "title": "Plan", "created_at": 10, "updated_at": 20, "pinned": True, "status": "running",
            "imported_from": {"agent": "codex"}, "group": "g"}})),
        _logged("c1", _record(2, "node.put", {"payload": {
            "id": "u1", "role": "user", "output": "hello\n  there", "predecessor": "ROOT"}})),
        _logged("c1", _record(3, "node.put", {"payload": {
            "id": "a1", "role": "assistant", "output": "hi", "predecessor": "u1",
            "usage": {"input_tokens": 7, "output_tokens": 3}}})),
        _logged("c1", _record(4, "node.patch", {"id": "a1", "set": {"output": "hi there"}})),
        _logged("c1", _record(5, "meta.patch", {"set": {}, "unset": ["pinned"]})),
        _logged("c1", _record(6, "file.put", {"name": "x", "content": "y"})),
    ]
    assert ci.apply_records(connection, items) == len(items)
    row = connection.execute(
        "SELECT title, preview, created_at, updated_at, pinned, status, origin, grp, last_seq, node_count,"
        " input_tokens, output_tokens FROM conversations WHERE id = 'c1'").fetchone()
    assert row == ("Plan", "hello there", 10.0, 20.0, 0, "idle", "codex", "g", 3, 2, 7, 3)
    records = connection.execute(
        "SELECT seq, kind, node_id, role, predecessor, text_chars FROM records"
        " WHERE conversation_id = 'c1' ORDER BY seq").fetchall()
    assert records == [(1, "node.put", "u1", "user", "ROOT", 13), (2, "node.put", "a1", "assistant", "u1", 2),
                       (3, "node.patch", "a1", None, None, 8)]
    # A later batch continues the sequence.
    ci.apply_records(connection, [_logged("c1", _record(7, "node.delete", {"ids": ["a1"]}))])
    assert connection.execute("SELECT max(seq) FROM records").fetchone()[0] == 4


def test_watermark_keeps_size_identity_and_tail(tmp_path: Path) -> None:
    log = tmp_path / "main.jsonl"
    log.write_bytes(encode_record(1, "node.put", {"payload": {"id": "u1", "role": "user", "output": "x"}}))
    connection = ci.open_index(tmp_path / ci.INDEX_FILENAME)
    with connection:
        batch = ci.IndexBatch(connection)
        batch.watermark("c1", "main.jsonl", log, log.stat().st_size)
    size, file_id, tail = connection.execute(
        "SELECT indexed_size, file_id, tail FROM log_watermarks WHERE conversation_id = 'c1'").fetchone()
    assert size == log.stat().st_size and file_id == log.stat().st_ino
    assert bytes.fromhex(tail) == log.read_bytes()[-ci.TAIL_BYTES:]


def test_writer_batches_and_readers_see_commits(tmp_path: Path) -> None:
    path = tmp_path / ci.INDEX_FILENAME
    log = tmp_path / "main.jsonl"
    lines = [encode_record(index, "node.put", {"payload": {"id": f"n{index}", "role": "user", "output": f"m{index}"}})
             for index in range(1, 601)]
    log.write_bytes(b"".join(lines))
    records, _, damaged = read_appended(log)
    assert not damaged
    writer = ci.IndexWriter(path, batch_writes=100, batch_seconds=0.05)
    try:
        offset = 0
        for line, record in zip(lines, records):
            writer.submit(ci.LoggedRecord("c1", "main.jsonl", offset, len(line), record))
            offset += len(line)
        assert writer.flush()
        reader = ci.open_reader(path)
        try:
            count, last = reader.execute(
                "SELECT count(*), max(seq) FROM records WHERE conversation_id = 'c1'").fetchone()
            assert (count, last) == (600, 600)
            row = reader.execute("SELECT log, offset, length FROM records WHERE conversation_id = 'c1' AND seq = 600")
            log_name, at, length = row.fetchone()
            assert log.read_bytes()[at:at + length] == lines[-1]
            assert reader.execute("SELECT preview FROM conversations WHERE id = 'c1'").fetchone()[0] == "m600"
        finally:
            reader.close()
    finally:
        writer.close()


def test_module_imports_only_the_standard_library() -> None:
    import ast
    tree = ast.parse(Path(ci.__file__).read_text(encoding="utf-8"))
    imported = {alias.name.split(".")[0] for node in ast.walk(tree) if isinstance(node, ast.Import)
                for alias in node.names}
    imported |= {node.module.split(".")[0] for node in ast.walk(tree)
                 if isinstance(node, ast.ImportFrom) and node.module and node.level == 0}
    assert imported <= {"__future__", "logging", "os", "queue", "sqlite3", "threading", "time",
                        "dataclasses", "pathlib", "typing"}


def test_repeat_quarantine_preserves_both_sets_of_sidecars(tmp_path, monkeypatch):
    path = tmp_path / ci.INDEX_FILENAME
    monkeypatch.setattr(ci.time, "time", lambda: 1.0)
    monkeypatch.setattr(ci.time, "time_ns", lambda: 1000000000)
    targets = []
    for value in (b"one", b"two"):
        for suffix in ("", "-wal", "-shm"):
            Path(f"{path}{suffix}").write_bytes(value)
        targets.append(ci.move_aside(path))
    for target, value in zip(targets, (b"one", b"two")):
        for suffix in ("", "-wal", "-shm"):
            assert Path(f"{target}{suffix}").read_bytes() == value
