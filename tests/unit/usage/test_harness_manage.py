"""Third-party harness sessions moved to OpenProgram's trash, put back and erased (``manage``)."""
from __future__ import annotations

import importlib
import json
import os
import sqlite3
import time
from pathlib import Path

import pytest

from openprogram.host._platform import locking
from openprogram.host._platform.filesystem import deep_directory
from openprogram.models.usage import harnesses as oa
from openprogram.models.usage.harnesses import agy, manage
from openprogram.models.usage.harnesses.store import Store
from openprogram.state.store import SessionStore
from openprogram.state.store.session.external_import import app_removals
from openprogram.state.store.session.external_import.ledger import Ledger

SID = "3f1c2a40-1111-4d1e-9a52-3c0f6e1d8b21"
THREAD = "019a0000-aaaa-7bbb-8ccc-000000000001"
SUB_THREAD = "019a0000-aaaa-7bbb-8ccc-000000000002"
OLD = time.time() - 3600


@pytest.fixture
def homes(tmp_path, monkeypatch):
    claude, codex, gemini = tmp_path / "claude", tmp_path / "codex", tmp_path / "agy"
    for path in (claude / "projects", codex / "sessions", gemini / "brain"):
        path.mkdir(parents=True)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(claude))
    monkeypatch.setenv("CLAUDE_APP_DIR", str(tmp_path / "ClaudeApp"))
    monkeypatch.setenv("CODEX_HOME", str(codex))
    monkeypatch.setattr(agy, "homes", lambda: [gemini])
    monkeypatch.setattr(oa, "_store", Store(tmp_path / "state" / "harnesses.db"))
    monkeypatch.setattr(oa, "_last_scan", 0.0)
    monkeypatch.setattr(oa, "enabled", lambda: True)
    monkeypatch.setattr(importlib.import_module("openprogram.models.usage.harnesses.report"), "price",
                        lambda provider, model: None)
    monkeypatch.setattr(app_removals, "trash_root", lambda: tmp_path / "state" / "trash" / "sessions")
    return claude, codex, gemini


def _age(*paths: Path) -> None:
    """Written an hour ago: not running."""
    for path in map(deep_directory, paths):
        for root, dirs, names in os.walk(path) if path.is_dir() else [(path.parent, [], [path.name])]:
            for name in names + dirs:
                os.utime(Path(root) / name, (OLD, OLD))
        os.utime(path, (OLD, OLD))


def _lines(path: Path, records) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r) + "\n" for r in records), encoding="utf-8")


def _claude_session(claude: Path, sid: str = SID) -> Path:
    transcript = claude / "projects" / "-work-app" / f"{sid}.jsonl"
    _lines(transcript, [
        {"type": "user", "sessionId": sid, "timestamp": "2099-01-01T00:00:00Z", "cwd": "/work/app",
         "message": {"role": "user", "content": "fix the login"}},
        {"type": "assistant", "sessionId": sid, "requestId": "r1", "timestamp": "2099-01-01T00:01:00Z",
         "cwd": "/work/app", "message": {"id": "m1", "model": "claude-test", "content": [{"type": "text", "text": "done"}],
                                         "usage": {"input_tokens": 10, "output_tokens": 5}}},
    ])
    _lines(transcript.with_suffix("") / "subagents" / "agent-1.jsonl", [{"type": "user", "sessionId": sid}])
    _lines(claude / "file-history" / sid / "a.txt", [{}])
    _lines(claude / "todos" / f"{sid}-agent-{sid}.json", [{}])
    _lines(claude / "history.jsonl", [{"display": "fix the login", "sessionId": sid}])
    _age(claude)
    return transcript


def _report():
    oa.scan()
    return oa.report(since=0, until=time.time() + 10**10)


def test_claude_session_moves_to_the_trash_and_back(homes):
    claude, _, _ = homes
    transcript = _claude_session(claude)
    before = _report()
    [row] = before["sessions"]
    assert (row["deletable"], row["undeletable"], row["files"]) == (True, "", 4)
    calls = next(a for a in before["agents"] if a["agent"] == "claude_code")["calls"]

    out = manage.delete("claude_code", [SID])
    assert out["refused"] == []
    [entry] = out["moved"]
    assert (entry["agent"], entry["id"], entry["title"], entry["cwd"], entry["files"]) == \
        ("claude_code", SID, "fix the login", "/work/app", 4)
    assert not transcript.exists() and not transcript.with_suffix("").exists()
    assert not (claude / "file-history" / SID).exists() and not list((claude / "todos").glob("*.json"))
    assert (claude / "history.jsonl").exists()  # the up-arrow prompts stay
    note = json.loads((manage.trash_dir() / entry["key"] / manage.MANIFEST).read_text())
    assert {item["from"] for item in note["items"]} == {
        str(transcript), str(transcript.with_suffix("")), str(claude / "file-history" / SID),
        str(claude / "todos" / f"{SID}-agent-{SID}.json")}

    # Out of the list, still in the totals.
    after = _report()
    assert after["sessions"] == [] and [t["key"] for t in after["trash"]] == [entry["key"]]
    claude_row = next(a for a in after["agents"] if a["agent"] == "claude_code")
    assert (claude_row["calls"], claude_row["sessions"]) == (calls, 0)

    restored = manage.restore(entry["key"])
    assert restored["id"] == SID and transcript.exists()
    assert (claude / "file-history" / SID / "a.txt").exists()
    assert manage.trash() == [] and not (manage.trash_dir() / entry["key"]).exists()
    assert [s["id"] for s in _report()["sessions"]] == [SID]


def test_a_running_or_open_session_is_refused(homes):
    claude, _, _ = homes
    transcript = _claude_session(claude)
    os.utime(transcript, None)  # written just now
    assert manage.Finder().find("claude_code", SID).reason == manage.RUNNING
    assert manage.delete("claude_code", [SID]) == {"moved": [], "refused": [{"id": SID, "reason": "running"}]}
    assert transcript.exists()

    _age(transcript)
    # A running claude has it open (its sessions/<pid>.json).
    _lines(claude / "sessions" / f"{os.getpid()}.json", [])
    (claude / "sessions" / f"{os.getpid()}.json").write_text(json.dumps(
        {"pid": os.getpid(), "sessionId": SID, "status": "idle"}))
    assert manage.delete("claude_code", [SID])["refused"] == [{"id": SID, "reason": "open"}]
    assert transcript.exists()
    assert manage.delete("antigravity", ["x"])["refused"] == [{"id": "x", "reason": "app"}]
    assert manage.delete("claude_code", ["../etc"])["refused"] == [{"id": "../etc", "reason": "gone"}]


def test_restore_refuses_when_the_place_is_taken_again(homes):
    claude, _, _ = homes
    transcript = _claude_session(claude)
    [entry] = manage.delete("claude_code", [SID])["moved"]
    transcript.write_text("{}\n")
    with pytest.raises(manage.ManageError, match="is there again"):
        manage.restore(entry["key"])
    # Nothing moved: the entry is whole and the new file untouched.
    assert transcript.read_text() == "{}\n" and not transcript.with_suffix("").exists()
    assert [t["key"] for t in manage.trash()] == [entry["key"]]


def test_purge_erases_one_or_all(homes):
    claude, _, _ = homes
    _claude_session(claude, SID)
    _claude_session(claude, "s-two")
    first = manage.delete("claude_code", [SID])["moved"][0]
    manage.delete("claude_code", ["s-two"])
    assert manage.purge(first["key"]) == 1 and [t["id"] for t in manage.trash()] == ["s-two"]
    with pytest.raises(manage.ManageError):
        manage.purge("claude_code/../../x")
    assert manage.purge() == 1 and manage.trash() == []


def _rollout(path: Path, thread: str, parent: str | None = None) -> None:
    source = {"subagent": {"thread_spawn": {"parent_thread_id": parent}}} if parent else "cli"
    _lines(path, [
        {"type": "session_meta", "timestamp": "2099-01-01T00:00:00Z",
         "payload": {"id": thread, "cwd": "/work/app", "originator": "codex_cli_rs", "source": source}},
        {"type": "turn_context", "timestamp": "2099-01-01T00:00:01Z", "payload": {"model": "gpt-test"}},
        {"type": "response_item", "timestamp": "2099-01-01T00:00:02Z",
         "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "hi"}]}},
        {"type": "event_msg", "timestamp": "2099-01-01T00:00:03Z",
         "payload": {"type": "token_count", "info": {"last_token_usage": {"input_tokens": 9, "output_tokens": 1, "total_tokens": 10},
                                                     "total_token_usage": {"total_tokens": 10}}}},
    ])


def _catalog(codex: Path) -> Path:
    db = codex / "sqlite" / "codex.db"
    db.parent.mkdir(parents=True)
    con = sqlite3.connect(db)
    con.executescript(
        "CREATE TABLE local_thread_catalog_hosts (host_id TEXT, host_kind TEXT);"
        "CREATE TABLE local_thread_catalog (host_id TEXT, thread_id TEXT, title TEXT, PRIMARY KEY (host_id, thread_id));"
        "CREATE TABLE local_thread_catalog_metadata (id INTEGER PRIMARY KEY, catalog_revision INTEGER);"
        "INSERT INTO local_thread_catalog_hosts VALUES ('h', 'local');"
        f"INSERT INTO local_thread_catalog VALUES ('h', '{THREAD}', 'fix it'), ('h', 'other', 'keep');"
        "INSERT INTO local_thread_catalog_metadata VALUES (1, 7);")
    con.commit()
    con.close()
    return db


def test_codex_thread_rollouts_subagents_and_catalog_row_move_together(homes):
    _, codex, _ = homes
    day = codex / "sessions" / "2099" / "01" / "01"
    main = day / f"rollout-2099-01-01T00-00-00-{THREAD}.jsonl"
    _rollout(main, THREAD)
    segment = day / f"rollout-2099-01-01T01-00-00-{THREAD}_{SUB_THREAD[:-1]}9.jsonl.zst"
    segment.write_bytes(b"\x28\xb5\x2f\xfd")
    sub = day / f"rollout-2099-01-01T00-05-00-{SUB_THREAD}.jsonl"
    _rollout(sub, SUB_THREAD, parent=THREAD)
    other = day / "rollout-2099-01-01T00-00-00-019a0000-aaaa-7bbb-8ccc-000000000003.jsonl"
    _rollout(other, "019a0000-aaaa-7bbb-8ccc-000000000003")
    db = _catalog(codex)
    _age(codex / "sessions")
    rows = {s["id"]: s for s in _report()["sessions"]}
    assert rows[THREAD]["files"] == 3 and rows[THREAD]["deletable"]
    assert manage.details("codex", THREAD)["messages"] == 1

    [entry] = manage.delete("codex", [THREAD])["moved"]
    assert not main.exists() and not segment.exists() and not sub.exists() and other.exists()
    con = sqlite3.connect(db)
    assert con.execute("SELECT thread_id FROM local_thread_catalog").fetchall() == [("other",)]
    assert con.execute("SELECT catalog_revision FROM local_thread_catalog_metadata").fetchone() == (8,)
    con.close()
    assert not (codex / "thread-writer-locks" / f"{THREAD}.lock").exists()

    manage.restore(entry["key"])
    assert main.exists() and segment.exists() and sub.exists()
    con = sqlite3.connect(db)
    assert sorted(con.execute("SELECT thread_id, title FROM local_thread_catalog").fetchall()) == \
        [(THREAD, "fix it"), ("other", "keep")]
    con.close()


def test_codex_thread_a_running_codex_holds_is_refused(homes):
    _, codex, _ = homes
    main = codex / "sessions" / f"rollout-2099-01-01T00-00-00-{THREAD}.jsonl"
    _rollout(main, THREAD)
    _age(main)
    locks = codex / "thread-writer-locks"
    locks.mkdir()
    fd = os.open(locks / f"{THREAD}.lock", os.O_RDWR | os.O_CREAT)
    try:
        locking.whole_file_flock(fd, locking.LOCK_EX)
        assert manage.delete("codex", [THREAD])["refused"] == [{"id": THREAD, "reason": "open"}]
        assert main.exists()
    finally:
        os.close(fd)
    assert manage.delete("codex", [THREAD])["moved"]


def _summaries(home: Path, rows: list[tuple[str, str, str]]) -> None:
    con = sqlite3.connect(home / "conversation_summaries.db")
    con.execute("CREATE TABLE conversation_summaries (conversation_id TEXT, title TEXT, preview TEXT, "
                "workspace_uris TEXT, last_modified_time TEXT, parent_conversation_id TEXT, agent_name TEXT)")
    con.executemany("INSERT INTO conversation_summaries VALUES (?, ?, '', '', '', ?, '')",
                    [(cid, title, parent) for cid, title, parent in rows])
    con.commit()
    con.close()


def test_agy_conversation_moves_with_its_subagents_unless_agy_holds_it(homes):
    _, _, home = homes
    _summaries(home, [("conv-1", "Landing copy", ""), ("sub-1", "", "conv-1"), ("conv-2", "Other", "")])
    for cid in ("conv-1", "sub-1", "conv-2"):
        _lines(home / "brain" / cid / ".system_generated" / "logs" / "transcript_full.jsonl", [
            {"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT", "content": "write it"},
            {"step_index": 1, "source": "MODEL", "type": "PLANNER_RESPONSE", "content": "here"}])
        (home / "conversations").mkdir(exist_ok=True)
        (home / "conversations" / f"{cid}.db").write_bytes(b"")
    (home / "conversations" / "conv-1.db-wal").write_bytes(b"")
    (home / "annotations").mkdir()
    (home / "annotations" / "conv-1.pbtxt").write_text("")
    _age(home)
    assert manage.details("agy", "conv-1")["messages"] == 2

    presence = home / "presence"
    presence.mkdir()
    fd = os.open(presence / "sub-1.lock", os.O_RDWR | os.O_CREAT)
    try:
        locking.whole_file_flock(fd, locking.LOCK_EX)
        assert manage.delete("agy", ["conv-1"])["refused"] == [{"id": "conv-1", "reason": "open"}]
    finally:
        os.close(fd)

    [entry] = manage.delete("agy", ["conv-1"])["moved"]
    gone = [home / "brain" / "conv-1", home / "brain" / "sub-1", home / "conversations" / "conv-1.db",
            home / "conversations" / "conv-1.db-wal", home / "conversations" / "sub-1.db",
            home / "annotations" / "conv-1.pbtxt"]
    assert not any(p.exists() for p in gone)
    assert (home / "brain" / "conv-2").exists() and (home / "conversation_summaries.db").exists()
    manage.restore(entry["key"])
    assert all(p.exists() for p in gone)


def test_the_synced_conversation_is_archived_while_in_the_trash(homes, tmp_path):
    claude, _, _ = homes
    _claude_session(claude)
    store = SessionStore(tmp_path / "sessions")
    try:
        store.create_session("local_1", "main", title="fix the login", source="claude-code",
                             imported_from={"agent": "claude-code", "source_id": SID})
        ledger = Ledger(tmp_path / "ledger")
        ledger.put("claude-code", SID, {"session_id": "local_1", "turns": 1})
        ledger.save()

        [entry] = manage.delete("claude_code", [SID], store=store, ledger_root=tmp_path / "ledger")["moved"]
        row = store.get_session("local_1")
        assert row["archived"] and row["imported_from"][app_removals.FLAG]

        # The app shows it (a stray file at its place): the sync leaves it archived while in the trash.
        assert app_removals.in_trash() == {f"claude-code:{SID}"}
        app_removals.follow(store, tmp_path / "ledger", {"claude-code": lambda source_id, entry: False})
        assert store.get_session("local_1")["archived"]

        manage.restore(entry["key"], store=store)
        row = store.get_session("local_1")
        assert not row["archived"] and app_removals.FLAG not in row["imported_from"]
    finally:
        store.close()


def test_what_cannot_be_put_back_after_a_failed_delete_stays_in_the_trash(homes, monkeypatch):
    _, codex, _ = homes
    names = [f"rollout-2099-01-01T0{n}-00-00-{THREAD}.jsonl" for n in range(3)]
    rollouts = [codex / "sessions" / name for name in names]
    for path in rollouts:
        _rollout(path, THREAD)
    _age(*rollouts)
    before = [path.read_bytes() for path in rollouts]
    move = manage._move

    def held(src, dst):
        # The third file cannot be moved, and the first is held open once it is in the trash.
        if src == rollouts[2] or dst == rollouts[0]:
            raise PermissionError(13, "in use", str(src))
        move(src, dst)

    monkeypatch.setattr(manage, "_move", held)
    [refused] = manage.delete("codex", [THREAD])["refused"]
    assert refused["reason"] == "failed" and "can be restored from the trash" in refused["error"]
    assert [path.exists() for path in rollouts] == [False, True, True]
    [entry] = manage.trash()
    assert (entry["id"], entry["files"], entry["size"]) == (THREAD, 1, len(before[0]))

    monkeypatch.setattr(manage, "_move", move)
    manage.restore(entry["key"])
    assert [path.read_bytes() for path in rollouts] == before and manage.trash() == []


def test_a_restore_stopped_part_way_can_be_finished(homes, monkeypatch):
    claude, _, _ = homes
    transcript = _claude_session(claude)
    [entry] = manage.delete("claude_code", [SID])["moved"]
    beside, move = transcript.with_suffix(""), manage._move

    def held(src, dst):
        # The transcript goes back and cannot be taken again; its folder cannot go back.
        if dst == beside or src == transcript:
            raise PermissionError(13, "in use", str(src))
        move(src, dst)

    monkeypatch.setattr(manage, "_move", held)
    with pytest.raises(PermissionError):
        manage.restore(entry["key"])
    assert transcript.exists() and not beside.exists()

    monkeypatch.setattr(manage, "_move", move)
    manage.restore(entry["key"])
    assert (beside / "subagents" / "agent-1.jsonl").exists() and manage.trash() == []


def test_paths_past_260_characters_move_to_the_trash_and_back(homes, tmp_path, monkeypatch):
    claude, _, _ = homes
    deep = deep_directory(tmp_path / "state" / ("d" * 120) / ("e" * 120))
    monkeypatch.setattr(app_removals, "trash_root", lambda: Path(str(deep).removeprefix("\\\\?\\")) / "trash")
    transcript = _claude_session(claude)
    inner = transcript.with_suffix("") / "subagents" / ("f" * 120) / ("g" * 120 + ".jsonl")
    _lines(deep_directory(inner), [{"type": "user"}])
    # The file last written is deep below the session's folder: the session is at work.
    assert manage.delete("claude_code", [SID])["refused"] == [{"id": SID, "reason": "running"}]
    _age(claude)

    [entry] = manage.delete("claude_code", [SID])["moved"]
    assert entry["files"] == 5 and not transcript.exists()
    assert [t["key"] for t in manage.trash()] == [entry["key"]] and manage.trashed() == {("claude_code", SID)}
    manage.restore(entry["key"])
    assert transcript.exists() and deep_directory(inner).exists() and manage.trash() == []

    [entry] = manage.delete("claude_code", [SID])["moved"]
    assert manage.purge(entry["key"]) == 1 and not (deep / "trash" / entry["key"]).exists()


def test_a_file_another_program_reads_for_a_moment_is_moved(homes, monkeypatch):
    _, codex, _ = homes
    main = codex / "sessions" / f"rollout-2099-01-01T00-00-00-{THREAD}.jsonl"
    _rollout(main, THREAD)
    _age(main)
    with open(main, "rb") as reader:
        # Windows refuses to rename an open file; the reader is done by the time it is tried again.
        monkeypatch.setattr(time, "sleep", lambda seconds: reader.close())
        assert manage.delete("codex", [THREAD])["refused"] == []
    assert not main.exists()
