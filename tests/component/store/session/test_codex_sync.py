"""The person's Codex conversations live in OpenProgram, linked to their threads."""
from __future__ import annotations

import json
import sqlite3

import pytest

from openprogram.runtime.harnesses.codex.engine import _synced_since
from openprogram.runtime.harnesses.handoff import plan_thread, write_record
from openprogram.state.store import SessionStore
from openprogram.state.store.session.external_import import codex_sync, codex_threads

COLUMNS = ("id TEXT PRIMARY KEY, rollout_path TEXT, cwd TEXT, title TEXT, name TEXT, model TEXT,"
           " model_provider TEXT, updated_at INTEGER, updated_at_ms INTEGER, source TEXT,"
           " originator TEXT, archived INTEGER, has_user_event INTEGER")


def _turn(turn_id: str, ask: str, answer: str, minute: int) -> list[dict]:
    ts = f"2026-10-02T09:{minute:02d}:00Z"
    return [
        {"type": "event_msg", "timestamp": ts, "payload": {"type": "task_started", "turn_id": turn_id}},
        {"type": "turn_context", "timestamp": ts, "payload": {"turn_id": turn_id, "model": "gpt-test"}},
        {"type": "response_item", "timestamp": ts, "payload": {
            "type": "message", "role": "user", "content": [{"type": "input_text", "text": ask}]}},
        {"type": "response_item", "timestamp": ts, "payload": {
            "type": "message", "role": "assistant", "content": [{"type": "output_text", "text": answer}]}},
    ]


class Codex:
    """A Codex home with a state database and rollouts."""

    def __init__(self, home):
        self.home = home
        home.mkdir()
        self.db = home / "state_5.sqlite"
        with sqlite3.connect(self.db) as connection:
            connection.execute(f"CREATE TABLE threads ({COLUMNS})")

    def thread(self, thread_id: str, turns: list[list[dict]], *, source="vscode", originator="Codex Desktop",
               provider="openai", updated=1000, archived=0, user=1, cwd="/work/repo") -> None:
        path = self.home / "sessions" / f"rollout-{thread_id}.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        records = [{"type": "session_meta", "timestamp": "2026-10-02T09:00:00Z",
                    "payload": {"id": thread_id, "cwd": cwd, "originator": originator}}]
        records += [r for turn in turns for r in turn]
        path.write_text("".join(json.dumps(r) + "\n" for r in records), encoding="utf-8")
        with sqlite3.connect(self.db) as connection:
            connection.execute(
                "INSERT OR REPLACE INTO threads VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (thread_id, str(path), cwd, f"Thread {thread_id}", None, "gpt-test", provider,
                 updated, updated * 1000, source, originator, archived, user))

    def providers(self) -> dict[str, str]:
        with sqlite3.connect(self.db) as connection:
            return dict(connection.execute("SELECT id, model_provider FROM threads").fetchall())


@pytest.fixture
def codex(tmp_path):
    return Codex(tmp_path / "codex")


@pytest.fixture
def store(tmp_path):
    s = SessionStore(tmp_path / "sessions")
    yield s
    s.close()


def _sync(codex, store, tmp_path):
    return codex_sync.sync(home=codex.home, store=store, agent_id="main")


def _texts(store, session_id) -> list[str]:
    head = store.get_session(session_id)["head_id"]
    return [m["content"] for m in store.get_branch(session_id, head) if m["role"] in ("user", "assistant")]


def test_only_conversations_are_listed_and_moved(codex, monkeypatch) -> None:
    monkeypatch.setattr(codex_threads, "RECENT_SECONDS", 0)
    codex.thread("app", [_turn("t1", "hi", "hello", 1)])
    codex.thread("cli", [_turn("t1", "hi", "hello", 1)], source="cli", updated=2000)
    codex.thread("exec", [_turn("t1", "hi", "hello", 1)], source="exec")
    codex.thread("old", [_turn("t1", "hi", "hello", 1)], archived=1)
    assert [t.id for t in codex_threads.threads(codex.home)] == ["cli", "app"]
    codex.thread("blank", [], user=0)

    # Every app and terminal thread moves, archived ones too; exec runs stay.
    assert codex_threads.move_provider(codex.home, "openprogram", from_provider="openai") == 4
    assert codex.providers() == {"app": "openprogram", "cli": "openprogram", "exec": "openai",
                                 "old": "openprogram", "blank": "openprogram"}
    codex_threads.move_provider(codex.home, "openai", from_provider="openprogram")
    assert set(codex.providers().values()) == {"openai"}


def test_a_thread_becomes_a_session_that_runs_in_codex(codex, store, tmp_path) -> None:
    codex.thread("app", [_turn("t1", "Summarise the repo", "It has a README.", 1)])
    [result] = _sync(codex, store, tmp_path)
    assert result["status"] == "created"
    sid = result["session_id"]
    row = store.get_session(sid)
    assert (row["source"], row["harness"], row["provider_override"], row["model_override"]) == \
        ("codex", "codex", "codex-harness", "gpt-test")
    record = row["harness_threads"]["codex-harness"]["main"]
    assert record["thread_id"] == "app" and record["shared"] and record["seen"] == row["head_id"]
    assert _texts(store, sid) == ["Summarise the repo", "It has a README."]
    # The sidebar's row says which agent runs it.
    listed = next(r for r in store.list_sessions(limit=10) if r["id"] == sid)
    assert listed["harness"] == "codex"
    # The next turn sent here continues the same Codex thread.
    history = store.get_branch(sid, row["head_id"])
    assert plan_thread(row["harness_threads"]["codex-harness"], "main", history).thread_id == "app"

    assert _sync(codex, store, tmp_path) == []  # nothing new: not read again


def test_turns_made_in_the_app_arrive_and_our_own_do_not_twice(codex, store, tmp_path) -> None:
    codex.thread("app", [_turn("t1", "one", "first", 1)])
    sid = _sync(codex, store, tmp_path)[0]["session_id"]

    def own(current):
        records = dict(current["codex-harness"])
        records["main"] = {**records["main"], "own_turns": ["t2"]}
        return {**current, "codex-harness": records}
    store.update_session_dict(sid, "harness_threads", own)

    codex.thread("app", [_turn("t1", "one", "first", 1), _turn("t2", "two", "second", 2),
                         _turn("t3", "three", "third", 3)], updated=2000)
    [result] = _sync(codex, store, tmp_path)
    assert result["status"] == "appended"
    assert _texts(store, sid) == ["one", "first", "three", "third"]
    row = store.get_session(sid)
    record = row["harness_threads"]["codex-harness"]["main"]
    assert record["seen"] == row["head_id"]
    assert _synced_since(row["harness_threads"]["codex-harness"], "app", record["synced_at"] - 1)
    assert not _synced_since(row["harness_threads"]["codex-harness"], "app", record["synced_at"] + 1)


def test_a_thread_started_here_gets_only_the_apps_later_turns(codex, store, tmp_path) -> None:
    store.create_session("local_mine", "main", title="Mine")
    write_record(store, "local_mine", "codex-harness", "main", {"thread_id": "ours", "seen": None, "at": 1})
    codex.thread("ours", [_turn("t1", "asked here", "answered", 1)], originator="OpenProgram")
    [result] = _sync(codex, store, tmp_path)
    assert (result["session_id"], result["status"]) == ("local_mine", "unchanged")

    codex.thread("ours", [_turn("t1", "asked here", "answered", 1), _turn("t2", "from the app", "ok", 2)],
                 originator="OpenProgram", updated=2000)
    [result] = _sync(codex, store, tmp_path)
    assert result["status"] == "appended"
    assert _texts(store, "local_mine") == ["from the app", "ok"]


def test_a_shared_thread_is_resumed_only_when_it_saw_the_latest_message() -> None:
    history = [{"id": "u1", "role": "user"}, {"id": "a1", "role": "assistant"}]
    records = {"main": {"thread_id": "app", "seen": "a1", "shared": True}}
    assert plan_thread(records, "b2", history).action == "resume"
    moved_on = history + [{"id": "u2", "role": "user"}, {"id": "a2", "role": "assistant"}]
    plan = plan_thread(records, "b2", moved_on)
    assert (plan.action, plan.thread_id, [m["id"] for m in plan.missed]) == ("resume", "app", ["u2", "a2"])


def test_a_compressed_rollout_is_read(codex, store, tmp_path) -> None:
    import zstandard
    codex.thread("old", [_turn("t1", "asked long ago", "answered", 1)])
    rollout = codex.home / "sessions" / "rollout-old.jsonl"
    packed = rollout.with_name(rollout.name + ".zst")
    packed.write_bytes(zstandard.ZstdCompressor().compress(rollout.read_bytes()))
    rollout.unlink()  # Codex keeps the uncompressed name in its state
    [result] = _sync(codex, store, tmp_path)
    assert result["status"] == "created"
    assert _texts(store, result["session_id"]) == ["asked long ago", "answered"]


def test_compression_after_sync_preserves_the_live_session(codex, store, tmp_path, monkeypatch) -> None:
    import os
    import zstandard
    from openprogram.state.store.session.external_import import app_removals, service
    from tests.support.sources import entry_of
    from openprogram.state.store.session.external_import.live import Follower

    monkeypatch.setattr(service, "_default_agent_id", lambda: "main")
    monkeypatch.setattr(app_removals, "in_trash", lambda: set())
    codex.thread("old", [_turn("t1", "asked long ago", "answered", 1)])
    [result] = _sync(codex, store, tmp_path)
    sid = result["session_id"]
    root = tmp_path / "ledger"
    follower = Follower(claude_homes=[], claude_app=tmp_path / "Claude", dsh_home=tmp_path / "dsh",
                        codex_home=codex.home, antigravity_homes=[], cursor_homes=[], hermes_homes=[],
                        store=store)
    rollout = codex.home / "sessions" / "rollout-old.jsonl"
    packed = rollout.with_name(rollout.name + ".zst")
    packed.write_bytes(zstandard.ZstdCompressor().compress(rollout.read_bytes()))
    os.utime(packed, (1000, 1000))
    rollout.unlink()
    follower.wake(everything=True)
    assert not store.get_session(sid).get("archived")
    assert entry_of(store, "codex", "old")["path"] == str(packed)
    assert _texts(store, sid) == ["asked long ago", "answered"]

    # An older build followed the stale path and archived it. Only undo automatic archives.
    meta = store.get_session(sid)["imported_from"]
    store.update_session(sid, archived=True, imported_from={**meta, app_removals.FLAG: True})
    follower.wake(everything=True)
    assert not store.get_session(sid)["archived"]
    assert app_removals.FLAG not in store.get_session(sid)["imported_from"]
    store.update_session(sid, archived=True)
    follower.wake(everything=True)
    assert store.get_session(sid)["archived"]


def test_rollback_then_partial_prompt_keeps_history_and_link(codex, store, tmp_path):
    old = _turn("a", "first", "old", 1)
    codex.thread("app", [old])
    sid = _sync(codex, store, tmp_path)[0]["session_id"]
    previous = store.get_session(sid)["head_id"]
    rollback = [{"type": "event_msg", "timestamp": "2026-10-02T09:02:00Z",
                 "payload": {"type": "thread_rolled_back", "num_turns": 1}}]
    new = _turn("b", "second", "new", 3)
    for part in (new[:-1], new):
        codex.thread("app", [old, rollback, part])
        _sync(codex, store, tmp_path)
    assert _texts(store, sid) == ["second", "new"]
    assert [m["content"] for m in store.get_branch(sid, previous)] == ["first", "old"]
    assert store.get_branch_ids(sid) == [m["id"] for m in store.get_branch(sid)]
    assert _sync(codex, store, tmp_path) == []


def test_source_replaced_at_same_timestamp(codex, store, tmp_path):
    import os
    codex.thread("app", [_turn("a", "ask", "old", 1)])
    sid = _sync(codex, store, tmp_path)[0]["session_id"]
    path = codex.home / "sessions" / "rollout-app.jsonl"
    stamp = path.stat().st_mtime_ns
    replacement = path.with_suffix(".new")
    replacement.write_bytes(path.read_bytes().replace(b'"old"', b'"new"'))
    os.utime(replacement, ns=(stamp, stamp))
    os.replace(replacement, path)
    _sync(codex, store, tmp_path)
    assert _texts(store, sid) == ["ask", "new"]


def test_unreadable_catalogue_during_compression_is_not_a_deletion(codex, store, tmp_path, monkeypatch):
    import zstandard
    from openprogram.state.store.session.external_import import service
    from openprogram.state.store.session.external_import.live import Follower

    monkeypatch.setattr(service, "_default_agent_id", lambda: "main")
    codex.thread("s", [_turn("a", "first", "A", 1)])
    sid = _sync(codex, store, tmp_path)[0]["session_id"]
    follower = Follower(claude_homes=[], claude_app=tmp_path / "Claude", dsh_home=tmp_path / "dsh",
                        codex_home=codex.home, antigravity_homes=[], cursor_homes=[], hermes_homes=[], store=store)
    follower.wake(everything=True)
    path = codex.home / "sessions" / "rollout-s.jsonl"
    packed = path.with_suffix(".jsonl.zst")
    packed.write_bytes(zstandard.ZstdCompressor().compress(path.read_bytes()))
    path.unlink()

    def check(statement, archived):
        with sqlite3.connect(codex.db) as connection:
            connection.execute(statement)
        follower.wake(everything=True)
        assert bool(store.get_session(sid).get("archived")) == archived

    check("ALTER TABLE threads RENAME TO unavailable", False)
    check("ALTER TABLE unavailable RENAME TO threads", False)
    check("UPDATE threads SET archived=1", True)
    check("UPDATE threads SET archived=0", False)
    packed.unlink()
    check("DELETE FROM threads", True)


@pytest.mark.parametrize("also_changed_first_answer", [False, True])
def test_repeated_prompt_after_rollback_keeps_the_previous_reply(codex, store, tmp_path, also_changed_first_answer):
    first = _turn("a", "first", "A", 1)
    old = _turn("b", "same", "B", 2)
    codex.thread("s", [first, old])
    sid = _sync(codex, store, tmp_path)[0]["session_id"]
    previous = store.get_session(sid)["head_id"]
    rollback = [{"type": "event_msg", "timestamp": "2026-10-02T09:02:00Z",
                 "payload": {"type": "thread_rolled_back", "num_turns": 1}}]
    # Changing an earlier answer forces comparison of the whole source.
    answer = "corrected A" if also_changed_first_answer else "A"
    codex.thread("s", [_turn("a", "first", answer, 1), old, rollback, _turn("c", "same", "C", 2)])
    _sync(codex, store, tmp_path)
    assert _texts(store, sid) == ["first", answer, "same", "C"]
    assert [m["content"] for m in store.get_branch(sid, previous)] == ["first", answer, "same", "B"]
    assert store.get_session(sid)["head_id"] != previous
    assert _sync(codex, store, tmp_path) == []


def test_legacy_rollout_without_turn_ids_corrects_its_answer_in_place(codex, store, tmp_path):
    codex.thread("s", [_turn("unused", "same", "A", 1)[2:]])
    sid = _sync(codex, store, tmp_path)[0]["session_id"]
    previous = store.get_session(sid)["head_id"]
    codex.thread("s", [_turn("unused", "same", "corrected", 1)[2:]])
    _sync(codex, store, tmp_path)
    assert _texts(store, sid) == ["same", "corrected"]
    assert store.get_session(sid)["head_id"] == previous
    assert _sync(codex, store, tmp_path) == []


def test_repeated_prompt_with_an_old_position_stays_in_its_project(codex, store, tmp_path, monkeypatch):
    from openprogram.state.store.project import project_store
    from openprogram.state.store.session.external_import import placing
    from tests.support.sources import entry_of, put_entry

    # The fixture folders stand for workspaces, which ordinarily live outside the temporary directory.
    monkeypatch.setattr(placing, "_chat_folder", lambda _cwd: False)
    monkeypatch.setattr("openprogram.state.store.session.session_store.default_store", lambda: store)
    first, second = tmp_path / "alpha", tmp_path / "beta"
    for folder in (first, second):
        folder.mkdir()
        codex.thread(folder.name, [_turn("a", "same", "old", 1)], cwd=str(folder))
    sessions = {r["source_id"]: r["session_id"] for r in _sync(codex, store, tmp_path)}
    sid = sessions["alpha"]
    old = store.get_session(sid)["head_id"]
    position = entry_of(store, "codex", "alpha")
    position.pop("message_id", None)
    put_entry(store, sid, "codex", "alpha", position)
    codex.thread("alpha", [_turn("b", "same", "new", 1)], cwd=str(first))
    _sync(codex, store, tmp_path)
    assert _texts(store, sid) == ["same", "new"]
    assert [m["content"] for m in store.get_branch(sid, old)] == ["same", "old"]
    assert _texts(store, sessions["beta"]) == ["same", "old"]
    for folder in (first, second):
        project = project_store.project_for_session(sessions[folder.name])
        assert project is not None and project.path == str(folder.resolve())


def test_mixed_sources_wait_for_codex_without_blocking_other_archives(codex, store, tmp_path, monkeypatch):
    from openprogram.state.store.session.external_import import app_removals, service
    from openprogram.state.store.session.external_import.live import Follower
    from openprogram.state.store.session.external_import.model import CLAUDE_CODE
    from tests.support.sources import put_entry

    monkeypatch.setattr(service, "_default_agent_id", lambda: "main")
    codex.thread("s", [_turn("a", "first", "A", 1)])
    sid = _sync(codex, store, tmp_path)[0]["session_id"]
    app = tmp_path / "Claude"
    follower = Follower(claude_homes=[], claude_app=app, dsh_home=tmp_path / "dsh",
                        codex_home=codex.home, antigravity_homes=[], cursor_homes=[], hermes_homes=[], store=store)
    follower.wake(everything=True)
    store.append_message("separate", {"id": "msg", "role": "user", "content": "hello"})
    put_entry(store, sid, CLAUDE_CODE, "shared", {"engine": True})
    put_entry(store, "separate", CLAUDE_CODE, "alone", {"turns": 1})
    metadata = app / "claude-code-sessions" / "acct" / "org"
    metadata.mkdir(parents=True)
    for source in ("shared", "alone"):
        (metadata / f"local_{source}.json").write_text(json.dumps({"cliSessionId": source, "isArchived": True}))

    def check(statement, archived):
        with sqlite3.connect(codex.db) as connection:
            connection.execute(statement)
        follower.wake(everything=True)
        assert store.get_session("separate")["archived"]
        row = store.get_session(sid)
        assert bool(row.get("archived")) == archived
        assert bool(row["imported_from"].get(app_removals.FLAG)) == archived

    check("ALTER TABLE threads RENAME TO unavailable", False)
    check("ALTER TABLE unavailable RENAME TO threads", False)
    check("UPDATE threads SET archived=1", True)
    check("UPDATE threads SET archived=0", False)


def test_codex_reasoning_effort_syncs_from_sqlite_and_rollout_at_rest(codex, store, tmp_path) -> None:
    from openprogram.state.store.session.branch_config import config_for_branch

    turn_1 = _turn("t1", "plan it", "planned", 1)
    turn_1[1]["payload"]["effort"] = "high"
    codex.thread("eff-1", [turn_1])
    with sqlite3.connect(codex.db) as connection:
        connection.execute("ALTER TABLE threads ADD COLUMN reasoning_effort TEXT")
        connection.execute("UPDATE threads SET reasoning_effort = 'high' WHERE id = 'eff-1'")

    [result] = _sync(codex, store, tmp_path)
    sid = result["session_id"]
    row = store.get_session(sid)
    cfg = config_for_branch(row, row.get("active_branch_id"))
    assert (cfg["model_override"], cfg["thinking_effort"]) == ("gpt-test", "high")

    # Switching reasoning_effort in Codex's SQLite state at rest propagates without a new turn.
    with sqlite3.connect(codex.db) as connection:
        connection.execute("UPDATE threads SET reasoning_effort = 'xhigh' WHERE id = 'eff-1'")
    _sync(codex, store, tmp_path)
    row = store.get_session(sid)
    cfg = config_for_branch(row, row.get("active_branch_id"))
    assert cfg["thinking_effort"] == "xhigh"


def test_codex_is_pinned_syncs_at_rest_with_anti_clobber(codex, store, tmp_path) -> None:
    codex.thread("pin-1", [_turn("t1", "hello", "hi", 1)])
    with sqlite3.connect(codex.db) as connection:
        connection.execute("ALTER TABLE threads ADD COLUMN is_pinned INTEGER NOT NULL DEFAULT 0")
        connection.execute("UPDATE threads SET is_pinned = 1 WHERE id = 'pin-1'")

    [result] = _sync(codex, store, tmp_path)
    sid = result["session_id"]
    assert store.get_session(sid)["pinned"] is True

    # Local unpin in OpenProgram must NOT be clobbered while Codex still reports is_pinned=1.
    store.update_session(sid, pinned=False)
    _sync(codex, store, tmp_path)
    assert store.get_session(sid)["pinned"] is False

    # Re-pin locally, then Codex itself unpins at rest -> sync propagates False.
    store.update_session(sid, pinned=True)
    with sqlite3.connect(codex.db) as connection:
        connection.execute("UPDATE threads SET is_pinned = 0 WHERE id = 'pin-1'")
    _sync(codex, store, tmp_path)
    assert store.get_session(sid)["pinned"] is False


def test_what_is_archived_in_codex_shows_here_as_soon_as_its_list_moved(codex, store, tmp_path, monkeypatch):
    from openprogram.state.store.session.external_import import live, service
    from tests.support.sources import entry_of

    monkeypatch.setattr(service, "_default_agent_id", lambda: "main")
    monkeypatch.setattr(live, "LIST_SPACING_SECONDS", 0.0)
    monkeypatch.setattr(live, "REST", 0.0)
    codex.thread("a", [_turn("t", "first", "A", 1)])
    codex.thread("b", [_turn("u", "second", "B", 2)])
    follower = live.Follower(claude_homes=[], claude_app=tmp_path / "Claude", dsh_home=tmp_path / "dsh",
                             codex_home=codex.home, antigravity_homes=[], cursor_homes=[], hermes_homes=[], store=store)
    follower.wake(everything=True)
    sid = entry_of(store, "codex", "a")["session_id"]
    for archived in (1, 0):
        with sqlite3.connect(codex.db) as connection:
            connection.execute("UPDATE threads SET archived=? WHERE id='a'", (archived,))
        follower.wake(paths={str(codex.db)})
        assert bool(store.get_session(sid).get("archived")) == bool(archived)
        assert not store.get_session(entry_of(store, "codex", "b")["session_id"]).get("archived")


def test_a_list_that_cannot_be_read_now_archives_nothing(tmp_path):
    from openprogram.state.store.session.external_import import deepseek_harness

    log = tmp_path / "sessions" / "p" / "one" / deepseek_harness.LOG_NAME
    listed = tmp_path / "storages" / "workspace.json"
    for path in (log, listed):
        path.parent.mkdir(parents=True)
    log.write_bytes(b"")
    listed.write_text(json.dumps({"tables": {"workspaces": {"w": {"path": "/r", "sessionIds": ["one"]}}}}))
    assert [one.id for one in deepseek_harness.conversations(tmp_path)] == ["one"]
    listed.write_text('{"tables"')
    assert [one.id for one in deepseek_harness.conversations(tmp_path)] == ["one"]
