"""The append-only session log: records, fold, damage."""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from openprogram.state.store.session.files import session_log, session_state_file
from openprogram.state.store.session.files.session_log import (
    SessionLog,
    decode_line,
    encode_record,
    fold_records,
    read_log_file,
)


def _node(node_id: str, seq: int, **extra) -> dict:
    return {"id": node_id, "seq": seq, "role": "user", "metadata": {}, **extra}


def test_a_line_round_trips_and_its_checksum_catches_a_changed_byte():
    line = encode_record(7, "node.put", {"payload": {"id": "n", "output": "中文"}})[:-1]
    assert decode_line(line)["data"]["payload"]["output"] == "中文"
    assert decode_line(line.replace("中".encode(), "文".encode())) is None


def test_the_fold_applies_puts_patches_deletes_and_meta(tmp_path: Path):
    log = SessionLog(tmp_path / "s")
    log.write_history(0, "user", "a", _node("a", 0))
    log.write_history(1, "user", "b", _node("b", 1, output="old"))
    log.patch_node("b", {"output": "new"}, {"status": "done"})
    log.write_history(2, "user", "c", _node("c", 2))
    log.delete_nodes(["c"])
    log.write_meta({"title": "t", "head_id": "b"})
    log.write_meta({"head_id": "a"})

    nodes = {n["id"]: n for n in SessionLog(tmp_path / "s").list_history()}
    assert set(nodes) == {"a", "b"}
    assert nodes["b"]["output"] == "new" and nodes["b"]["metadata"]["status"] == "done"
    assert SessionLog(tmp_path / "s").read_meta() == {"head_id": "a"}


def test_large_stream_metadata_stays_small_and_replays_losslessly(tmp_path: Path):
    root = tmp_path / "s"
    log = SessionLog(root)
    log.write_history(0, "assistant", "reply", _node("reply", 0))
    extra = json.dumps({"blocks": [{"type": "tool", "result": "mail tree " * 6000}]})
    log.patch_node("reply", {"output": "partial"}, {"extra": extra}, quiet=True)

    assert log.main_path.stat().st_size < len(extra) // 10
    assert SessionLog(root).list_history()[0]["metadata"]["extra"] == extra


def test_meta_writes_record_only_what_changed(tmp_path: Path):
    log = SessionLog(tmp_path / "s")
    log.write_meta({"title": "t", "branches": {"x": 1}})
    log.write_meta({"title": "t", "branches": {"x": 1}, "head_id": "n"})
    log.write_meta({"title": "t", "branches": {"x": 1}, "head_id": "n"})

    records = read_log_file(log.main_path)
    assert [r["data"]["set"] for r in records[1:]] == [{"head_id": "n"}]


def test_earlier_versions_stay_in_the_log(tmp_path: Path):
    log = SessionLog(tmp_path / "s")
    log.write_history(0, "user", "a", _node("a", 0, output="first"))
    log.patch_node("a", {"output": "second"})
    log.delete_nodes(["a"])

    text = log.main_path.read_text(encoding="utf-8")
    assert "first" in text and "second" in text
    assert log.list_history() == []


def test_a_line_cut_short_is_not_a_record_and_the_next_writer_removes_it(tmp_path: Path):
    log = SessionLog(tmp_path / "s")
    log.write_history(0, "user", "a", _node("a", 0))
    with open(log.main_path, "ab") as handle:
        handle.write(b'{"ts":9,"type":"node.put","data":{"payl')

    assert [n["id"] for n in SessionLog(tmp_path / "s").list_history()] == ["a"]

    session_log._prepared_files.clear()
    SessionLog(tmp_path / "s").write_history(1, "user", "b", _node("b", 1))
    assert [r["data"]["payload"]["id"] for r in read_log_file(log.main_path)] == ["a", "b"]


def test_reading_passes_over_a_damaged_line(tmp_path: Path):
    log = SessionLog(tmp_path / "s")
    log.write_history(0, "user", "a", _node("a", 0))
    with open(log.main_path, "ab") as handle:
        handle.write(b"garbage\n")
    log.write_history(1, "user", "b", _node("b", 1))

    assert [r["data"]["payload"]["id"] for r in read_log_file(log.main_path)] == ["a", "b"]


def test_a_process_without_the_worker_lock_writes_its_own_file(tmp_path: Path):
    session_log.release_main_writer()
    log = SessionLog(tmp_path / "s")
    log.write_history(0, "code", "child", _node("child", 0))

    assert not log.main_path.exists()
    assert len(list(log.agent_directory.glob("*.jsonl"))) == 1
    assert [n["id"] for n in SessionLog(tmp_path / "s").list_history()] == ["child"]


def test_records_from_two_processes_fold_in_time_order(tmp_path: Path):
    main = SessionLog(tmp_path / "s")
    main.write_history(0, "user", "a", _node("a", 0, output="main"))
    script = (
        "import sys;from openprogram.state.store.session.files.session_log import SessionLog;"
        "SessionLog(sys.argv[1]).patch_node('a',{'output':'child'})"
    )
    subprocess.run([sys.executable, "-c", script, str(tmp_path / "s")], check=True)

    assert main.stale()
    assert main.list_history()[0]["output"] == "child"
    assert len(list(main.agent_directory.glob("*.jsonl"))) == 1


def test_the_fold_reads_only_what_was_appended(tmp_path: Path, monkeypatch):
    log = SessionLog(tmp_path / "s")
    log.write_history(0, "user", "a", _node("a", 0, content="one"))
    assert [node["id"] for node in log.list_history()] == ["a"]
    offsets = []
    original = session_log.read_appended
    monkeypatch.setattr(session_log, "read_appended",
                        lambda path, start=0, **kw: (offsets.append(start), original(path, start, **kw))[1])
    log.write_history(1, "user", "b", _node("b", 1))
    assert [node["id"] for node in log.list_history()] == ["a", "b"]
    assert len(offsets) == 1 and offsets[0] > 0


def test_a_later_patch_leaves_an_earlier_read_alone(tmp_path: Path):
    log = SessionLog(tmp_path / "s")
    log.write_history(0, "user", "a", _node("a", 0, content="one"))
    before = log.list_history()
    log.patch_node("a", {"content": "two"})
    assert before[0]["content"] == "one"
    assert log.list_history()[0]["content"] == "two"


def test_a_line_that_sorts_early_folds_in_time_order(tmp_path: Path, monkeypatch):
    log = SessionLog(tmp_path / "s")
    log.write_history(0, "user", "a", _node("a", 0, content="old"))
    log.list_history()
    agents = log.agent_directory
    agents.mkdir(parents=True, exist_ok=True)
    (agents / "other.jsonl").write_bytes(encode_record(1, "node.patch", {"id": "a", "set": {"content": "earliest"}}))
    # The record is older than the put already applied, so the put still wins.
    assert log.list_history()[0]["content"] == "old"


def test_a_replaced_file_is_read_again_from_the_start(tmp_path: Path):
    log = SessionLog(tmp_path / "s")
    log.write_history(0, "user", "a", _node("a", 0))
    log.list_history()
    log.main_path.write_bytes(encode_record(5, "node.put", {"payload": _node("z", 0)}))
    assert [node["id"] for node in log.list_history()] == ["z"]


def test_state_documents_live_in_the_log_with_their_history(tmp_path: Path):
    from openprogram.state.store.session.session_store.service import SessionStore

    store = SessionStore(tmp_path)
    store._open("s", create_if_missing=True)[0]._ensure_init()
    todos = store.state_file("s", "todos.json")
    assert not todos.exists()
    with pytest.raises(FileNotFoundError):
        todos.read_text()
    todos.write_text('{"v": 1}')
    todos.write_text('{"v": 2}')
    assert store.state_file("s", "todos.json").read_text() == '{"v": 2}'
    assert not (store._session_dir("s") / "todos.json").exists()
    session = store._session_dir("s")
    versions = [record["data"]["content"]
                for path in (session / "main.jsonl", *(session / "agents").glob("*.jsonl"))
                for record in read_log_file(path) if record["type"] == "file.put"]
    assert versions == ['{"v": 1}', '{"v": 2}']
    assert store.state_file("s", "todos.json").with_suffix(".lock").parent == store._session_dir("s")


def test_one_append_picks_its_file_once_when_the_writer_role_changes(tmp_path, monkeypatch):
    from itertools import cycle

    answers = cycle([True, False])
    monkeypatch.setattr(session_log, "is_main_writer", lambda: next(answers))
    log = session_log.SessionLog(tmp_path / "session")

    log.append_state_file("first.json", "1")
    log.append_state_file("second.json", "2")

    assert log.main_path.exists()
    assert list(log.agent_directory.glob("*.jsonl"))


def test_a_stream_line_folds_onto_the_reply(tmp_path: Path):
    log = SessionLog(tmp_path / "s")
    trace = {"blocks": [{"type": "text", "text": "Hel"}], "stream_seq": 1, "kept": True}
    log.write_history(0, "assistant", "r", _node("r", 0, output="Hel"))
    log.patch_node("r", {"output": "Hel"}, {"extra": json.dumps(trace)})
    log.stream_node("r", {"text": [0, "lo"], "output_tail": "lo", "stream_seq": 2}, quiet=True)
    log.stream_node("r", {"from": 1, "blocks": [{"type": "tool", "result": None}], "stream_seq": 3})
    log.stream_node("r", {"from": 1, "blocks": [{"type": "tool", "result": "ok"}], "stream_seq": 4,
                          "output": "Hello!"})

    node = SessionLog(tmp_path / "s").list_history()[0]
    assert node["output"] == "Hello!"
    assert json.loads(node["metadata"]["extra"]) == {
        "blocks": [{"type": "text", "text": "Hello"}, {"type": "tool", "result": "ok"}],
        "stream_seq": 4, "kept": True}


def test_a_trace_a_later_line_replaced_is_never_unpacked(tmp_path: Path, monkeypatch):
    """A cold open once decompressed every stored version of every reply's trace."""
    log = SessionLog(tmp_path / "s")
    log.write_history(0, "assistant", "r", _node("r", 0))
    for n in range(30):
        extra = json.dumps({"blocks": [{"type": "text", "text": f"{n:03d}" * 4000}]})
        log.patch_node("r", {"output": str(n)}, {"extra": extra}, quiet=True)
    unpacked = []
    original = session_log.unpack_extra
    monkeypatch.setattr(session_log, "unpack_extra", lambda packed: (unpacked.append(1), original(packed))[1])

    node = SessionLog(tmp_path / "s").list_history()[0]
    assert json.loads(node["metadata"]["extra"])["blocks"][0]["text"].startswith("029")
    assert len(unpacked) == 1


def test_a_long_reply_is_put_together_once_however_many_lines_it_streamed_in(tmp_path: Path, monkeypatch):
    """Each line once rebuilt the reply's whole text: 30,000 deltas of a 6.5 MB reply folded in 8.3 s."""
    log = SessionLog(tmp_path / "s")
    log.write_history(0, "assistant", "r", _node("r", 0, output=""))
    log.patch_node("r", {"output": ""}, {"extra": json.dumps({"blocks": [{"type": "thinking", "text": ""}]})})
    pieces = [f"piece {n} " for n in range(2_000)]
    for n, piece in enumerate(pieces[:1_000]):
        log.stream_node("r", {"text": [0, piece], "stream_seq": n}, quiet=True)
    log.stream_node("r", {"from": 1, "blocks": [{"type": "text", "text": ""}], "stream_seq": 1_000}, quiet=True)
    for n, piece in enumerate(pieces[1_000:], 1_001):
        log.stream_node("r", {"text": [1, piece], "output_tail": piece, "stream_seq": n}, quiet=True)
    joins = []
    original = session_log.join_text
    monkeypatch.setattr(session_log, "join_text",
                        lambda current, added: (joins.append(len(added)), original(current, added))[1])

    node = SessionLog(tmp_path / "s").list_history()[0]

    assert node["output"] == "".join(pieces[1_000:])
    assert json.loads(node["metadata"]["extra"]) == {
        "blocks": [{"type": "thinking", "text": "".join(pieces[:1_000])},
                   {"type": "text", "text": "".join(pieces[1_000:])}],
        "stream_seq": 2_000}
    # The output and each of the two blocks, each from all of its pieces.
    assert sorted(joins) == [1_000, 1_000, 1_000]


def test_text_streamed_after_a_replaced_output_or_block_lands_on_the_replacement(tmp_path: Path):
    log = SessionLog(tmp_path / "s")
    log.write_history(0, "assistant", "r", _node("r", 0, output="old"))
    log.patch_node("r", {"output": "old"}, {"extra": json.dumps({"blocks": [{"type": "text", "text": "old"}]})})
    log.stream_node("r", {"text": [0, " tail"], "output_tail": " tail"}, quiet=True)
    log.stream_node("r", {"from": 0, "blocks": [{"type": "text", "text": "new"}], "output": "new"}, quiet=True)
    log.stream_node("r", {"text": [0, " one"], "output_tail": " one"}, quiet=True)
    log.patch_node("r", {"output": "set"}, quiet=True)
    log.stream_node("r", {"text": [0, " two"], "output_tail": " two"}, quiet=True)
    log.stream_node("r", {"text": [3, "nowhere"]}, quiet=True)

    node = SessionLog(tmp_path / "s").list_history()[0]
    assert node["output"] == "set two"
    assert json.loads(node["metadata"]["extra"])["blocks"] == [{"type": "text", "text": "new one two"}]

    # A reader that already folded part of the reply gets the same text.
    reader = SessionLog(tmp_path / "s")
    reader.list_history()
    log.stream_node("r", {"text": [0, " three"], "output_tail": " three"}, quiet=True)
    node = reader.list_history()[0]
    assert node["output"] == "set two three"
    assert json.loads(node["metadata"]["extra"])["blocks"] == [{"type": "text", "text": "new one two three"}]


def _filled(root: Path, records: int) -> SessionLog:
    log = SessionLog(root)
    log.write_history(0, "user", "a", _node("a", 0))
    for n in range(records):
        log.patch_node("a", {"output": f"{n} " + "x" * 200})
    log.append_state_file("todos.json", "[1]")
    log.append_turn_record(session_log.RUN_ROWS_RECORD, {"rows": [{"n": 1}]})
    return log


def test_a_cold_fold_reads_the_checkpoint_and_only_the_lines_after_it(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(session_log, "CHECKPOINT_MIN_BYTES", 10_000)
    root = tmp_path / "s"
    log = _filled(root, 200)
    log.list_history()
    assert (root / "checkpoint" / "nodes.json").is_file()
    covered = log._writer_path().stat().st_size
    log.patch_node("a", {"output": "after"})

    starts = []
    original = session_log.read_appended
    monkeypatch.setattr(session_log, "read_appended",
                        lambda path, start=0, **kw: (starts.append(start), original(path, start, **kw))[1])
    reopened = SessionLog(root)
    assert reopened.list_history()[0]["output"] == "after"
    assert starts == [covered]
    assert reopened.read_run_rows() == [[{"n": 1}]]


def test_a_copied_conversation_folds_from_its_checkpoint(tmp_path: Path, monkeypatch):
    """A copy has new file ids and the same bytes: its checkpoint still holds."""
    import shutil

    monkeypatch.setattr(session_log, "CHECKPOINT_MIN_BYTES", 10_000)
    root = tmp_path / "s"
    log = _filled(root, 200)
    log.list_history()
    covered = log._writer_path().stat().st_size
    copy = tmp_path / "copy"
    shutil.copytree(root, copy)

    starts = []
    original = session_log.read_appended
    monkeypatch.setattr(session_log, "read_appended",
                        lambda path, start=0, **kw: (starts.append(start), original(path, start, **kw))[1])
    assert SessionLog(copy).list_history()[0]["output"].startswith("199 ")
    assert all(start == covered for start in starts)


def test_a_checkpoint_of_a_rewritten_log_is_not_used(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(session_log, "CHECKPOINT_MIN_BYTES", 10_000)
    root = tmp_path / "s"
    log = _filled(root, 200)
    log.list_history()
    main = log._writer_path()
    covered = main.stat().st_size
    # The same file, rewritten in place and longer than the part covered.
    lines = [encode_record(1, "node.put", {"payload": _node("z", 0)})]
    while sum(map(len, lines)) <= covered:
        lines.append(encode_record(len(lines) + 1, "node.patch", {"id": "z", "set": {"output": "w" * 300}}))
    inode = main.stat().st_ino
    with open(main, "r+b") as handle:
        handle.truncate(0)
        handle.write(b"".join(lines))
    assert main.stat().st_ino == inode
    assert [node["id"] for node in SessionLog(root).list_history()] == ["z"]


def test_state_files_and_run_rows_read_from_the_checkpoint(tmp_path: Path, monkeypatch):
    from openprogram.state.store.session.files import session_state_file
    monkeypatch.setattr(session_log, "CHECKPOINT_MIN_BYTES", 10_000)
    root = tmp_path / "s"
    _filled(root, 200).list_history()
    session_state_file.forget_directory(root)
    starts = []
    original = session_state_file.read_appended
    monkeypatch.setattr(session_state_file, "read_appended",
                        lambda path, start=0, **kw: (starts.append(start), original(path, start, **kw))[1])
    assert session_state_file.read_files(root) == {"todos.json": "[1]"}
    assert session_state_file.read_run_rows(root) == [[{"n": 1}]]
    assert starts == []


def test_run_rows_nobody_read_are_let_go_and_read_again_when_asked(tmp_path: Path, monkeypatch):
    from openprogram.state.store.session.files import session_state_file
    monkeypatch.setattr(session_log, "CHECKPOINT_MIN_BYTES", 10_000)
    root = tmp_path / "s"
    _filled(root, 200).list_history()
    monkeypatch.setattr(session_state_file, "_folded", type(session_state_file._folded)())
    assert session_state_file.read_files(root) == {"todos.json": "[1]"}

    assert session_state_file.release_idle_run_rows(3600) == 0
    assert session_state_file.release_idle_run_rows(0) == 1
    assert session_state_file._folded[str(root)].run_rows is None

    assert session_state_file.read_files(root) == {"todos.json": "[1]"}
    assert session_state_file.read_run_rows(root) == [[{"n": 1}]]


def test_update_node_skips_unchanged_fields_and_noops(tmp_path: Path):
    from openprogram.state.store import SessionNodeWriter, SessionStore
    from openprogram.state.store.session.nodes import Call

    store = SessionStore(tmp_path / "sessions")
    try:
        store.create_session("s1", "main", title="noop check")
        SessionNodeWriter(store, "s1").append(Call(
            id="n1",
            role="code",
            name="bash",
            input={"command": "echo " + "x" * 1000},
            output="initial",
            metadata={"status": "completed", "tool_call_id": "tc1"},
        ))
        main_log = store._session_dir("s1") / "main.jsonl"
        before_count = len(read_log_file(main_log))

        # Identical update appends 0 records.
        store.update_node(
            "s1",
            "n1",
            name="bash",
            input={"command": "echo " + "x" * 1000},
            output="initial",
            metadata={"status": "completed", "tool_call_id": "tc1"},
        )
        assert len(read_log_file(main_log)) == before_count

        # Changing only output writes a minimal node.patch without re-recording large unchanged input.
        store.update_node(
            "s1",
            "n1",
            name="bash",
            input={"command": "echo " + "x" * 1000},
            output="updated",
            metadata={"status": "completed", "tool_call_id": "tc1"},
        )
        records = read_log_file(main_log)
        assert len(records) == before_count + 1
        last_patch = records[-1]
        assert last_patch["type"] == "node.patch"
        assert last_patch["data"]["set"] == {"output": "updated"}
        assert "metadata" not in last_patch["data"]
    finally:
        store.close()


def test_read_meta_uses_meta_checkpoint_without_folding_nodes(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(session_log, "META_CHECKPOINT_MIN_BYTES", 1000)
    root = tmp_path / "s"
    log = SessionLog(root)
    log.write_history(0, "user", "a", _node("a", 0))
    log.write_meta({"title": "v1", "extra": 1})
    for n in range(40):
        log.patch_node("a", {"output": f"{n} " + "x" * 200})
    session_log._meta_cache.pop(str(root), None)

    assert SessionLog(root).read_meta() == {"title": "v1", "extra": 1}
    assert (root / "checkpoint" / "meta.json").is_file()

    covered = log._writer_path().stat().st_size
    log.write_meta({"title": "v2"})
    session_log._meta_cache.pop(str(root), None)

    starts = []
    original = session_log.read_appended
    monkeypatch.setattr(
        session_log,
        "read_appended",
        lambda path, start=0, **kw: (starts.append(start), original(path, start, **kw))[1],
    )
    monkeypatch.setattr(SessionLog, "_fold", lambda self: pytest.fail("read_meta must not fold nodes"))

    reopened = SessionLog(root)
    assert reopened.read_meta() == {"title": "v2"}
    assert starts == [covered]


def test_read_meta_invalidates_meta_checkpoint_on_rewritten_log(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(session_log, "META_CHECKPOINT_MIN_BYTES", 1000)
    root = tmp_path / "s"
    log = _filled(root, 40)
    log.write_meta({"title": "before"})
    session_log._meta_cache.pop(str(root), None)
    assert SessionLog(root).read_meta() == {"title": "before"}

    main = log._writer_path()
    covered = main.stat().st_size
    lines = [encode_record(1, "meta.patch", {"set": {"title": "rewritten"}})]
    while sum(map(len, lines)) <= covered:
        lines.append(encode_record(len(lines) + 1, "node.put", {"payload": _node(f"n{len(lines)}", len(lines), output="w" * 200)}))
    inode = main.stat().st_ino
    with open(main, "r+b") as handle:
        handle.truncate(0)
        handle.write(b"".join(lines))
    assert main.stat().st_ino == inode
    session_log._meta_cache.pop(str(root), None)

    assert SessionLog(root).read_meta() == {"title": "rewritten"}


def test_update_session_metadata_only_skips_opening_cold_session(tmp_path: Path, monkeypatch):
    from openprogram.state.store import SessionNodeWriter, SessionStore
    from openprogram.state.store.session.nodes import Call

    store = SessionStore(tmp_path / "sessions")
    try:
        store.create_session("s1", "main", title="initial")
        SessionNodeWriter(store, "s1").append(Call(
            id="n1",
            role="user",
            name="user",
            input="hello",
            output="hello",
        ))
        store._sessions.clear()
        monkeypatch.setattr(
            store,
            "_open",
            lambda *args, **kwargs: pytest.fail("metadata-only update_session must not _open cold session"),
        )
        store.update_session("s1", unread=False, title="Renamed")
        monkeypatch.undo()
        assert store.get_session("s1")["unread"] is False
        assert store.get_session("s1")["title"] == "Renamed"
        assert SessionLog(store._session_dir("s1")).read_meta()["title"] == "Renamed"
    finally:
        store.close()


def test_session_node_writer_append_is_idempotent_without_duplicate_node_put(tmp_path: Path):
    from openprogram.state.store import SessionNodeWriter, SessionStore
    from openprogram.state.store.session.nodes import Call

    store = SessionStore(tmp_path / "sessions")
    try:
        store.create_session("s1", "main", title="idempotent")
        writer = SessionNodeWriter(store, "s1")
        call = Call(id="reply_1", role="llm", output="hi", metadata={"status": "cancelled"})
        writer.append(call)
        main_log = store._session_dir("s1") / "main.jsonl"
        after_first = [r for r in read_log_file(main_log) if r.get("type") == "node.put"]
        assert len(after_first) == 1

        writer.append(Call(id="reply_1", role="llm", output="hi", metadata={"status": "cancelled"}))
        after_second = [r for r in read_log_file(main_log) if r.get("type") == "node.put"]
        assert len(after_second) == 1
    finally:
        store.close()


def test_fields_written_while_another_thread_reads_them_are_not_hidden(tmp_path, monkeypatch):
    """A read that a write overtook must not become what everyone reads next."""
    log = SessionLog(tmp_path / "conversation")
    log.write_meta({"head_id": "first"})
    session_log._meta_cache.clear()
    read_appended, overtaken = session_log.read_appended, []

    def read_then_lose_the_processor(*args, **kwargs):
        found = read_appended(*args, **kwargs)
        if not overtaken:
            overtaken.append(True)
            SessionLog(log.path)._append("meta.patch", {"set": {"head_id": "second"}}, durable=True)
        return found

    monkeypatch.setattr(session_log, "read_appended", read_then_lose_the_processor)
    assert log.read_meta() == {"head_id": "first"}  # what stood when the read began
    assert overtaken
    assert log.read_meta() == {"head_id": "second"}
    assert SessionLog(log.path).read_meta() == {"head_id": "second"}


@pytest.mark.parametrize("failure", ["short_write", "fsync"])
def test_metadata_batch_storage_failure_drops_all_patches(tmp_path, monkeypatch, failure):
    from openprogram.state.store.session.session_store import SessionStore

    db = SessionStore(tmp_path / "store")
    try:
        for node, previous in (("a", None), ("b", "a")):
            db.append_message("s", {
                "id": node, "predecessor": previous, "role": "user", "content": node,
            })
        log, _ = db._open("s")
        target = log._writer_path()
        baseline = target.read_bytes()
        write, fsync = session_log.os.write, session_log.os.fsync
        faulty = None

        def partial(fd, data):
            nonlocal faulty
            if fd == faulty and failure == "short_write":
                raise OSError("metadata write failed")
            if b'"batch_test"' in data:
                faulty = fd
                if failure == "short_write":
                    return write(fd, data[:len(data) // 2])
            return write(fd, data)

        def sync(fd):
            if fd == faulty and failure == "fsync":
                raise OSError("metadata flush failed")
            fsync(fd)

        patches = {"a": {"batch_test": 1}, "b": {"batch_test": 2}}
        with monkeypatch.context() as fault:
            fault.setattr(session_log.os, "write", partial)
            fault.setattr(session_log.os, "fsync", sync)
            with pytest.raises(OSError):
                db.merge_node_metadata_batch("s", patches)
        assert faulty is not None
        assert target.read_bytes() == baseline
        assert not any("batch_test" in row for row in db.get_branch("s"))
        db.merge_node_metadata_batch("s", patches)
        assert [row.get("batch_test") for row in db.get_branch("s")] == [1, 2]
        appended = target.read_bytes()[len(baseline):]
        assert appended.count(b"\n") == 1
        changed = [r["metadata"].get("batch_test") for r in SessionLog(log.path).list_history()]
        assert changed == [1, 2]
        # A crash leaving even the last byte unwritten exposes no patch.
        torn = SessionLog(tmp_path / "torn")
        torn.main_path.parent.mkdir(exist_ok=True)
        torn.main_path.write_bytes(baseline + appended[:-1])
        assert [r["metadata"].get("batch_test") for r in torn.list_history()] == [None, None]
    finally:
        db.close()


def test_a_metadata_batch_is_one_visible_change_with_all_ids(tmp_path, monkeypatch):
    from openprogram.state.store.session import conversation_index

    log = SessionLog(tmp_path / "s")
    for position, name in enumerate(("u1", "u2")):
        log.write_history(position, "user", name, _node(name, position))
    changes = []

    def observe(*change):
        changes.append(change)
        raise OSError("observer unavailable after durable append")

    monkeypatch.setattr(session_log, "_record_observer", observe)
    monkeypatch.setattr(session_log, "_record_observer_pid", session_log.os.getpid())
    offset = log.main_path.stat().st_size
    log.patch_metadata_batch({"u1": {"alpha": 1}, "u2": {"beta": 2}})
    assert changes == [("s", "node.patch", ("u1", "u2"), frozenset({"alpha", "beta"}))]
    line = log.main_path.read_bytes()[offset:]
    assert [node["metadata"] for node in log.list_history()] == [{"alpha": 1}, {"beta": 2}]
    item = conversation_index.LoggedRecord("s", "main.jsonl", offset, len(line), decode_line(line[:-1]))
    index = conversation_index.open_index(tmp_path / "index.sqlite")
    try:
        conversation_index.apply_records(index, [item])
        assert index.execute("SELECT node_id FROM records").fetchall() == [("u1,u2",)]
    finally:
        index.close()


def _damage_line(path: Path, containing: bytes) -> None:
    """Change one byte of the first line holding ``containing``."""
    lines = path.read_bytes().splitlines(keepends=True)
    at = next(i for i, line in enumerate(lines) if containing in line)
    lines[at] = lines[at].replace(b'"output"', b'"outpuT"', 1)
    path.write_bytes(b"".join(lines))


@pytest.mark.parametrize("checkpoint", [False, True])
def test_one_damaged_line_loses_only_itself(tmp_path: Path, monkeypatch, checkpoint):
    from openprogram.state.store import SessionStore

    if checkpoint:
        monkeypatch.setattr(session_log, "CHECKPOINT_MIN_BYTES", 1)
        monkeypatch.setattr(session_log, "META_CHECKPOINT_MIN_BYTES", 1)
    root = tmp_path / "sessions"
    store = SessionStore(root_path=root)
    store.create_session("s", "main", title="t")
    before = None
    for i in range(6):
        store.append_message("s", {"id": f"m{i}", "role": "user" if i % 2 == 0 else "assistant",
                                   "content": f"text {i}", "predecessor": before})
        before = f"m{i}"
    directory = store._session_dir("s")
    main = next(p for p in (directory / "main.jsonl", *directory.glob("agents/*.jsonl")) if p.exists())
    _damage_line(main, b'"id":"m2"')

    # Each new store is a restart; the last one reads what the earlier wrote.
    for written in ("late0", "late1", None):
        store = SessionStore(root_path=root)
        kept = [m["id"] for m in store.get_messages("s")]
        assert kept[:5] == ["m0", "m1", "m3", "m4", "m5"]
        branch = store.get_branch("s")
        assert [m["id"] for m in branch] == kept
        assert [m["id"] for m in branch if m.get("unreadable_before")] == ["m3"]
        if written:
            store.append_after_head("s", {"id": written, "role": "user", "content": written})
            store.state_file("s", "todo.json").write_text(written)
    assert kept[5:] == ["late0", "late1"]
    session_state_file.forget_directory(directory)
    assert store.state_file("s", "todo.json").read_text() == "late1"


def test_a_checkpoint_that_ended_at_a_damaged_line_is_not_used(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(session_log, "CHECKPOINT_MIN_BYTES", 1)
    log = SessionLog(tmp_path / "s")
    log.write_history(0, "user", "a", _node("a", 0))
    log.list_history()
    log.write_history(1, "user", "b", _node("b", 1))
    stored = log.path / "checkpoint" / "nodes.json"
    header, nodes = stored.read_text().splitlines()
    content = json.loads(header)
    content.pop("crc")
    for entry in content["positions"].values():
        # As a fold that stopped at the damaged line wrote it: at the file's end.
        body = log.main_path if log.main_path.exists() else next(log.agent_directory.glob("*.jsonl"))
        entry[0], entry[2] = body.stat().st_size, True
        entry[3] = session_log._tail_of(body, entry[0])
    assert session_log._write_checkpoint(log.path, "nodes.json", json.loads(nodes), header=content)
    assert [n["id"] for n in SessionLog(log.path).list_history()] == ["a", "b"]


def test_a_conversation_whose_head_line_is_damaged_still_opens(tmp_path: Path):
    from openprogram.state.store import SessionStore

    store = SessionStore(root_path=tmp_path / "sessions")
    store.create_session("s", "main")
    store.append_message("s", {"id": "u", "role": "user", "content": "hi"})
    store.append_message("s", {"id": "a", "role": "assistant", "content": "yes", "predecessor": "u"})
    directory = store._session_dir("s")
    _damage_line(next(p for p in (directory / "main.jsonl", *directory.glob("agents/*.jsonl")) if p.exists()), b'"id":"a"')
    assert [m["id"] for m in SessionStore(root_path=tmp_path / "sessions").get_branch("s")] == ["u"]
