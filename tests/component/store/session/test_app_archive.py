"""Tests for bidirectional archive synchronization across external harnesses."""
from __future__ import annotations

import json
import os
import sqlite3
import time
from pathlib import Path

import pytest

from openprogram.runtime.harnesses import archive_sync as app_archive
from openprogram.state.store import SessionStore
from openprogram.state.store.session.external_import import (
    antigravity,
    app_removals,
    cursor,
    service,
)
from tests.support.sources import entry_of, put_entry
from openprogram.state.store.session.external_import.live import Follower
from openprogram.state.store.session.external_import.model import (
    ANTIGRAVITY,
    CLAUDE_CODE,
    CODEX,
    CURSOR,
    DEEPSEEK_HARNESS,
    HERMES,
)


@pytest.fixture
def store(tmp_path):
    s = SessionStore(tmp_path / "sessions")
    yield s
    s.close()


@pytest.fixture(autouse=True)
def _enable_archive_sync(monkeypatch):
    monkeypatch.setattr(app_archive, "sync_enabled", lambda: True)
    monkeypatch.setattr(app_removals, "in_trash", lambda: set())


# -- Codex -------------------------------------------------------------------

def _make_codex_db(home: Path, threads: dict[str, int]) -> None:
    home.mkdir(parents=True, exist_ok=True)
    db = home / "state_5.sqlite"
    con = sqlite3.connect(str(db))
    con.execute("CREATE TABLE threads (id TEXT PRIMARY KEY, archived INTEGER NOT NULL DEFAULT 0)")
    for tid, arch in threads.items():
        con.execute("INSERT INTO threads (id, archived) VALUES (?, ?)", (tid, arch))
    con.commit()
    con.close()


def _make_codex_catalog(home: Path, thread_ids: list[str]) -> Path:
    db = home / "sqlite" / "codex.db"
    db.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(str(db))
    con.execute("CREATE TABLE local_thread_catalog_hosts (host_id TEXT PRIMARY KEY, host_kind TEXT)")
    con.execute("CREATE TABLE local_thread_catalog (host_id TEXT, thread_id TEXT)")
    con.execute("CREATE TABLE local_thread_catalog_metadata (id INTEGER PRIMARY KEY, catalog_revision INTEGER)")
    con.execute("INSERT INTO local_thread_catalog_hosts VALUES ('local-1', 'local')")
    con.execute("INSERT INTO local_thread_catalog_metadata VALUES (1, 1)")
    for tid in thread_ids:
        con.execute("INSERT INTO local_thread_catalog VALUES ('local-1', ?)", (tid,))
    con.commit()
    con.close()
    return db


def test_codex_archive_and_unarchive_syncs_all_branches_and_catalog(tmp_path, store, monkeypatch) -> None:
    from openprogram.runtime.harnesses.codex import client as codex_client

    codex_home = tmp_path / "codex"
    _make_codex_db(codex_home, {"th-1": 0, "th-2": 0})
    catalog_db = _make_codex_catalog(codex_home, ["th-1", "th-2"])

    calls: list[tuple[str, dict]] = []

    class FakeServer:
        def __init__(self):
            self.closed = False

        def request(self, method, params=None, **_kwargs):
            calls.append((method, params))
            tid = params["threadId"]
            con = sqlite3.connect(str(codex_home / "state_5.sqlite"))
            con.execute("UPDATE threads SET archived = ? WHERE id = ?",
                        (1 if method == "thread/archive" else 0, tid))
            con.commit()
            con.close()
            return {}

        def close(self):
            self.closed = True

    monkeypatch.setattr(codex_client, "binary_path", lambda: "/usr/bin/codex")
    monkeypatch.setattr(codex_client, "start_app_server", lambda _args, _env: FakeServer())

    store.create_session(
        "s-codex", "main", title="Codex", source=CODEX, archived=True,
        imported_from={"agent": CODEX, "source_id": "th-1"},
        harness_threads={"codex-harness": {
            "main": {"thread_id": "th-1"},
            "branch-2": {"thread_id": "th-2"},
        }},
    )
    outcomes = app_archive.sync_session_archive("s-codex", True, store=store, codex_home=codex_home)
    assert all(o.status == app_archive.SYNCED for o in outcomes)
    assert calls == [
        ("thread/archive", {"threadId": "th-1"}),
        ("thread/archive", {"threadId": "th-2"}),
    ]
    row = store.get_session("s-codex")
    assert row[app_archive.SYNC_FIELD]["status"] == app_archive.SYNCED
    assert row["imported_from"][app_removals.FLAG] is True

    con = sqlite3.connect(str(catalog_db))
    assert con.execute("SELECT COUNT(*) FROM local_thread_catalog").fetchone()[0] == 0
    con.close()

    # Idempotent when already archived
    calls.clear()
    outcomes = app_archive.sync_session_archive("s-codex", True, store=store, codex_home=codex_home)
    assert all(o.status == app_archive.SYNCED for o in outcomes)
    assert calls == []

    # Unarchive propagates and clears archived_in_app
    store.update_session("s-codex", archived=False)
    outcomes = app_archive.sync_session_archive("s-codex", False, store=store, codex_home=codex_home)
    assert all(o.status == app_archive.SYNCED for o in outcomes)
    assert calls == [
        ("thread/unarchive", {"threadId": "th-1"}),
        ("thread/unarchive", {"threadId": "th-2"}),
    ]
    assert app_removals.FLAG not in store.get_session("s-codex")["imported_from"]


def test_codex_deferred_when_thread_locked(tmp_path, store, monkeypatch) -> None:
    from openprogram.state.store.session.external_import import codex_threads

    codex_home = tmp_path / "codex"
    _make_codex_db(codex_home, {"th-locked": 0})
    monkeypatch.setattr(codex_threads, "locked_ids", lambda _h: {"th-locked"})

    store.create_session(
        "s-locked", "main", title="Codex", source=CODEX, archived=True,
        imported_from={"agent": CODEX, "source_id": "th-locked"},
    )
    [outcome] = app_archive.sync_session_archive("s-locked", True, store=store, codex_home=codex_home)
    assert outcome.status == app_archive.DEFERRED
    assert store.get_session("s-locked")[app_archive.SYNC_FIELD]["status"] == app_archive.DEFERRED


# -- Antigravity -------------------------------------------------------------

def test_antigravity_app_archives_when_running_defers_when_closed_and_skips_agy(tmp_path, store, monkeypatch) -> None:
    from openprogram.runtime.harnesses.antigravity import client as ag_client

    ag_home = tmp_path / "antigravity"
    agy_home = tmp_path / "antigravity-cli"
    ag_home.mkdir()
    agy_home.mkdir()

    posted: list[tuple[Path, str, bool]] = []
    running = [True]

    def fake_set_archived(cid: str, archived: bool, *, app_home=None, timeout=15.0):
        if not running[0]:
            return None
        posted.append((Path(app_home), cid, archived))
        return True

    monkeypatch.setattr(ag_client, "set_archived", fake_set_archived)
    monkeypatch.setattr(ag_client, "running", lambda *a, **kw: pytest.fail("must not launch Antigravity.app"))

    # 1. Antigravity App running -> synced immediately
    store.create_session(
        "s-ag", "main", title="AG", source=ANTIGRAVITY, archived=True,
        imported_from={"agent": ANTIGRAVITY, "source_id": "conv-app", "path": str(ag_home / "brain/conv-app/t.jsonl")},
    )
    [outcome] = app_archive.sync_session_archive(
        "s-ag", True, store=store, antigravity_homes=[ag_home, agy_home],
    )
    assert outcome.status == app_archive.SYNCED
    assert posted == [(ag_home, "conv-app", True)]

    # 2. Antigravity App closed -> deferred, never launches app
    running[0] = False
    store.update_session("s-ag", archived=False)
    [outcome] = app_archive.sync_session_archive(
        "s-ag", False, store=store, antigravity_homes=[ag_home, agy_home],
    )
    assert outcome.status == app_archive.DEFERRED
    assert store.get_session("s-ag")[app_archive.SYNC_FIELD]["status"] == app_archive.DEFERRED

    # 3. App comes back online -> flush_pending replays unarchive once backoff elapses
    running[0] = True
    attempted = app_archive.flush_pending(
        store=store, antigravity_homes=[ag_home, agy_home], now=time.time() + 60.0,
    )
    assert attempted == 1
    assert posted[-1] == (ag_home, "conv-app", False)
    assert store.get_session("s-ag")[app_archive.SYNC_FIELD]["status"] == app_archive.SYNCED

    # 4. agy CLI session -> unsupported
    store.create_session(
        "s-agy", "main", title="agy", source=ANTIGRAVITY, archived=True,
        imported_from={"agent": ANTIGRAVITY, "source_id": "conv-agy", "path": str(agy_home / "brain/conv-agy/t.jsonl")},
        harness_threads={"antigravity-harness": {"main": {"thread_id": "conv-agy", "via": "agy"}}},
    )
    [outcome] = app_archive.sync_session_archive(
        "s-agy", True, store=store, antigravity_homes=[ag_home, agy_home],
    )
    assert outcome.status == app_archive.UNSUPPORTED


def test_antigravity_inbound_archived_flag_in_conversations_fts(tmp_path, store, monkeypatch) -> None:
    monkeypatch.setattr(service, "_default_agent_id", lambda: "main")
    ag_home = tmp_path / "antigravity"
    for cid in ("conv-1", "conv-2"):
        transcript = ag_home / "brain" / cid / antigravity.TRANSCRIPT
        transcript.parent.mkdir(parents=True)
        transcript.write_text(
            json.dumps({"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT",
                        "created_at": "2026-10-01T10:00:00Z",
                        "content": f"<USER_REQUEST>\nhi {cid}\n</USER_REQUEST>"}) + "\n"
            + json.dumps({"step_index": 1, "source": "MODEL", "type": "PLANNER_RESPONSE",
                          "created_at": "2026-10-01T10:00:01Z", "content": "ok"}) + "\n",
            encoding="utf-8",
        )
    db = ag_home / "conversation_summaries.db"
    con = sqlite3.connect(str(db))
    con.execute("CREATE TABLE conversation_summaries (conversation_id TEXT PRIMARY KEY, title TEXT, preview TEXT, workspace_uris TEXT, last_modified_time TEXT, parent_conversation_id TEXT, agent_name TEXT)")
    con.execute("CREATE TABLE conversations_fts (conversation_id TEXT, archived INTEGER)")
    con.execute("INSERT INTO conversations_fts VALUES ('conv-1', 0), ('conv-2', 0)")
    con.commit()
    con.close()

    follower = Follower(
        claude_homes=[tmp_path / "claude"], claude_app=tmp_path / "Claude",
        dsh_home=tmp_path / "dsh", codex_home=tmp_path / "codex",
        antigravity_homes=[ag_home], cursor_homes=[], hermes_homes=[],
        store=store,
    )
    follower.wake(everything=True)
    sid1 = entry_of(store, ANTIGRAVITY, "conv-1")["session_id"]
    assert not store.get_session(sid1).get("archived")

    # Archive conv-1 in Antigravity's FTS table
    con = sqlite3.connect(str(db))
    con.execute("UPDATE conversations_fts SET archived = 1 WHERE conversation_id = 'conv-1'")
    con.commit()
    con.close()
    follower.wake(everything=True)
    assert store.get_session(sid1)["archived"] is True

    # Unarchive conv-1 in Antigravity
    con = sqlite3.connect(str(db))
    con.execute("UPDATE conversations_fts SET archived = 0 WHERE conversation_id = 'conv-1'")
    con.commit()
    con.close()
    follower.wake(everything=True)
    assert store.get_session(sid1)["archived"] is False


# -- Claude Desktop & CLI ----------------------------------------------------

def test_claude_desktop_archives_json_while_cli_is_unsupported(tmp_path, store) -> None:
    claude_app = tmp_path / "Claude"
    claude_home = tmp_path / "claude"
    meta_path = claude_app / "claude-code-sessions" / "acct" / "org" / "local_1.json"
    meta_path.parent.mkdir(parents=True)
    meta_path.write_text(json.dumps({"cliSessionId": "cc-desktop", "title": "Fix", "isArchived": False}))

    cli_transcript = claude_home / "projects" / "-repo" / "cc-cli.jsonl"
    cli_transcript.parent.mkdir(parents=True)
    cli_transcript.write_text('{"type":"user"}\n')

    # Desktop session syncs isArchived
    store.create_session(
        "s-cc-app", "main", title="CC", source=CLAUDE_CODE, archived=True,
        imported_from={"agent": CLAUDE_CODE, "source_id": "cc-desktop"},
    )
    [outcome] = app_archive.sync_session_archive(
        "s-cc-app", True, store=store, claude_app=claude_app, claude_homes=[claude_home],
    )
    assert outcome.status == app_archive.SYNCED
    assert json.loads(meta_path.read_text())["isArchived"] is True

    # Active in registry -> deferred
    reg_dir = claude_home / "sessions"
    reg_dir.mkdir(parents=True)
    (reg_dir / f"{os.getpid()}.json").write_text(json.dumps({"pid": os.getpid(), "sessionId": "cc-desktop"}))
    store.update_session("s-cc-app", archived=False)
    [outcome] = app_archive.sync_session_archive(
        "s-cc-app", False, store=store, claude_app=claude_app, claude_homes=[claude_home],
    )
    assert outcome.status == app_archive.DEFERRED
    assert json.loads(meta_path.read_text())["isArchived"] is True

    # CLI session -> unsupported and transcript untouched
    store.create_session(
        "s-cc-cli", "main", title="CLI", source=CLAUDE_CODE, archived=True,
        imported_from={"agent": CLAUDE_CODE, "source_id": "cc-cli", "path": str(cli_transcript)},
    )
    [outcome] = app_archive.sync_session_archive(
        "s-cc-cli", True, store=store, claude_app=claude_app, claude_homes=[claude_home],
    )
    assert outcome.status == app_archive.UNSUPPORTED
    assert cli_transcript.exists()


# -- DeepSeek Harness --------------------------------------------------------

def test_deepseek_harness_updates_workspace_json_and_skips_acp_only(tmp_path, store) -> None:
    dsh_home = tmp_path / "dsh"
    ws_path = dsh_home / "storages" / "workspace.json"
    ws_path.parent.mkdir(parents=True)
    ws_path.write_text(json.dumps({
        "global": {"archivedSessionIds": []},
        "tables": {"workspaces": {"ws-1": {"path": "/repo", "sessionIds": ["dsh-1"]}}},
    }))

    store.create_session(
        "s-dsh", "main", title="DSH", source=DEEPSEEK_HARNESS, archived=True,
        imported_from={"agent": DEEPSEEK_HARNESS, "source_id": "dsh-1"},
    )
    [outcome] = app_archive.sync_session_archive("s-dsh", True, store=store, dsh_home=dsh_home)
    assert outcome.status == app_archive.SYNCED
    data = json.loads(ws_path.read_text())
    assert data["global"]["archivedSessionIds"] == ["dsh-1"]
    assert data["tables"]["workspaces"]["ws-1"]["sessionIds"] == ["dsh-1"]

    store.update_session("s-dsh", archived=False)
    [outcome] = app_archive.sync_session_archive("s-dsh", False, store=store, dsh_home=dsh_home)
    assert outcome.status == app_archive.SYNCED
    assert json.loads(ws_path.read_text())["global"]["archivedSessionIds"] == []

    # ACP-only session not in workspace.json -> unsupported
    store.create_session(
        "s-dsh-acp", "main", title="ACP", archived=True,
        harness_threads={"deepseek-harness": {"main": {"thread_id": "dsh-acp-only"}}},
    )
    [outcome] = app_archive.sync_session_archive("s-dsh-acp", True, store=store, dsh_home=dsh_home)
    assert outcome.status == app_archive.UNSUPPORTED


# -- Cursor (inbound only) & Hermes / Gemini CLI (unsupported) ---------------

def test_cursor_inbound_is_archived_and_outbound_unsupported(tmp_path, store, monkeypatch) -> None:
    monkeypatch.setattr(service, "_default_agent_id", lambda: "main")
    cursor._listed.clear()
    cursor_home = tmp_path / "cursor" / "User"
    db = cursor_home / cursor.EDITOR_DB
    db.parent.mkdir(parents=True)
    con = sqlite3.connect(str(db))
    con.execute("CREATE TABLE cursorDiskKV (key TEXT PRIMARY KEY, value TEXT)")
    composer = {
        "composerId": "cur-1",
        "name": "Cursor Chat",
        "createdAt": 1_700_000_000_000,
        "lastUpdatedAt": 1_700_000_001_000,
        "isArchived": False,
        "fullConversationHeadersOnly": [{"bubbleId": "b1", "type": 1}, {"bubbleId": "b1r", "type": 2}],
    }
    composer2 = {
        "composerId": "cur-2",
        "name": "Active Chat",
        "createdAt": 1_700_000_000_000,
        "lastUpdatedAt": 1_700_000_001_000,
        "isArchived": False,
        "fullConversationHeadersOnly": [{"bubbleId": "b2", "type": 1}, {"bubbleId": "b2r", "type": 2}],
    }
    con.execute("INSERT INTO cursorDiskKV VALUES ('composerData:cur-1', ?)", (json.dumps(composer),))
    con.execute("INSERT INTO cursorDiskKV VALUES ('bubbleId:cur-1:b1', ?)",
                (json.dumps({"type": 1, "text": "hello"}),))
    con.execute("INSERT INTO cursorDiskKV VALUES ('bubbleId:cur-1:b1r', ?)",
                (json.dumps({"type": 2, "text": "hi back"}),))
    con.execute("INSERT INTO cursorDiskKV VALUES ('composerData:cur-2', ?)", (json.dumps(composer2),))
    con.execute("INSERT INTO cursorDiskKV VALUES ('bubbleId:cur-2:b2', ?)",
                (json.dumps({"type": 1, "text": "keep"}),))
    con.execute("INSERT INTO cursorDiskKV VALUES ('bubbleId:cur-2:b2r', ?)",
                (json.dumps({"type": 2, "text": "kept"}),))
    con.commit()
    con.close()

    follower = Follower(
        claude_homes=[tmp_path / "claude"], claude_app=tmp_path / "Claude",
        dsh_home=tmp_path / "dsh", codex_home=tmp_path / "codex",
        antigravity_homes=[], cursor_homes=[cursor_home], hermes_homes=[],
        store=store,
    )
    follower.wake(everything=True)
    sid1 = entry_of(store, CURSOR, "cur-1")["session_id"]
    assert not store.get_session(sid1).get("archived")

    # Archive cur-1 in Cursor DB -> OpenProgram archives it
    composer["isArchived"] = True
    con = sqlite3.connect(str(db))
    con.execute("UPDATE cursorDiskKV SET value = ? WHERE key = 'composerData:cur-1'", (json.dumps(composer),))
    con.commit()
    con.close()
    follower.wake(everything=True)
    assert store.get_session(sid1)["archived"] is True

    # Unarchive in Cursor DB -> OpenProgram restores it
    composer["isArchived"] = False
    con = sqlite3.connect(str(db))
    con.execute("UPDATE cursorDiskKV SET value = ? WHERE key = 'composerData:cur-1'", (json.dumps(composer),))
    con.commit()
    con.close()
    follower.wake(everything=True)
    assert store.get_session(sid1)["archived"] is False

    # Outbound on Cursor, Hermes, Gemini CLI -> unsupported
    for sid, agent in (("s-cur", CURSOR), ("s-her", HERMES), ("s-gem", app_archive.GEMINI_CLI)):
        store.create_session(
            sid, "main", title=sid, archived=True,
            imported_from={"agent": agent, "source_id": f"{sid}-ext"},
        )
        [outcome] = app_archive.sync_session_archive(sid, True, store=store)
        assert outcome.status == app_archive.UNSUPPORTED


# -- Anti-ping-pong, settings toggle, trash exclusion ------------------------

def test_pending_outbound_prevents_inbound_ping_pong(tmp_path, store, monkeypatch) -> None:
    from openprogram.runtime.harnesses.antigravity import client as ag_client

    ag_home = tmp_path / "antigravity"
    ag_home.mkdir()
    store.create_session(
        "s-pp", "main", title="PP", source=ANTIGRAVITY, archived=True,
        imported_from={"agent": ANTIGRAVITY, "source_id": "conv-pp",
                       "path": str(ag_home / "brain/conv-pp/t.jsonl"), app_removals.FLAG: True},
    )
    put_entry(store, "s-pp", ANTIGRAVITY, "conv-pp", {"turns": 1})

    # User unarchives in OpenProgram while Antigravity App is closed
    store.update_session("s-pp", archived=False)
    app_archive.schedule_sync("s-pp", False, store=store)
    row = store.get_session("s-pp")
    assert row[app_archive.SYNC_FIELD]["status"] == app_archive.PENDING
    assert app_removals.FLAG not in row["imported_from"]

    # Even if outbound is deferred (app closed), inbound app_removals must NOT re-archive s-pp
    monkeypatch.setattr(ag_client, "set_archived", lambda *a, **kw: None)
    app_archive.sync_session_archive("s-pp", False, store=store, antigravity_homes=[ag_home])
    assert store.get_session("s-pp")[app_archive.SYNC_FIELD]["status"] == app_archive.DEFERRED

    changed = app_removals.follow(store, {ANTIGRAVITY: lambda _id, _e: True})
    assert changed == set()
    assert store.get_session("s-pp")["archived"] is False


def test_one_taken_out_of_the_archive_here_is_not_archived_by_what_was_read_before(tmp_path, store, monkeypatch) -> None:
    """The follow process says what the apps show before the Worker tells them what waited."""
    from openprogram.state.store.session.external_import.live import Writer

    archived = {"th-1"}
    follower = Follower(codex_home=tmp_path / "codex", claude_homes=[], claude_app=tmp_path / "app",
                        dsh_home=tmp_path / "dsh", antigravity_homes=[], cursor_homes=[], hermes_homes=[])
    monkeypatch.setattr(follower, "_archived_threads", lambda: set(archived))
    monkeypatch.setattr(app_archive, "_sync_codex", lambda target, archive, **_kw: (
        archived.discard(target.source_id), app_archive.Outcome(app_archive.SYNCED, "", target))[1])
    monkeypatch.setattr(app_removals, "_outbound_flusher", app_archive.flush_pending)
    store.create_session("s-1", "main", title="Codex", source=CODEX, archived=False,
                         imported_from={"agent": CODEX, "source_id": "th-1"})
    store.update_session("s-1", **{app_archive.SYNC_FIELD: {"desired": False, "status": app_archive.PENDING, "tries": 0}})
    put_entry(store, "s-1", CODEX, "th-1", {"turns": 1})
    writer = Writer(store)
    for _ in range(2):
        writer.removals(follower.standing())
        assert store.get_session("s-1")["archived"] is False
    assert archived == set()
    archived.add("th-1")  # archived in Codex: followed as before
    assert writer.removals(follower.standing()) == {"s-1"}


def test_sync_disabled_and_trash_skipped(tmp_path, store, monkeypatch) -> None:
    monkeypatch.setattr(app_archive, "sync_enabled", lambda: False)
    store.create_session(
        "s-off", "main", title="Off", source=CODEX, archived=True,
        imported_from={"agent": CODEX, "source_id": "th-off"},
    )
    assert app_archive.sync_session_archive("s-off", True, store=store, codex_home=tmp_path / "codex") == []

    monkeypatch.setattr(app_archive, "sync_enabled", lambda: True)
    monkeypatch.setattr(app_removals, "in_trash", lambda: {f"{CODEX}:th-trashed"})
    store.create_session(
        "s-trash", "main", title="Trash", source=CODEX, archived=True,
        imported_from={"agent": CODEX, "source_id": "th-trashed"},
    )
    assert app_archive.resolve_targets(store.get_session("s-trash")) == []


def test_result_listener_fires_only_when_notify_and_deferred_or_failed(tmp_path, store, monkeypatch) -> None:
    from openprogram.runtime.harnesses.antigravity import client as ag_client

    ag_home = tmp_path / "antigravity"
    ag_home.mkdir()
    notified: list[tuple[str, dict]] = []
    app_archive.install(on_result=lambda sid, state: notified.append((sid, state)))
    try:
        store.create_session(
            "s-n1", "main", title="N1", source=ANTIGRAVITY, archived=True,
            imported_from={"agent": ANTIGRAVITY, "source_id": "c-n1", "path": str(ag_home / "brain/c-n1/t.jsonl")},
        )
        # Deferred with notify=False -> silent (reconcile retries don't spam)
        monkeypatch.setattr(ag_client, "set_archived", lambda *a, **kw: None)
        app_archive.sync_session_archive("s-n1", True, store=store, antigravity_homes=[ag_home], notify=False)
        assert notified == []

        # Deferred with notify=True -> listener fires
        app_archive.sync_session_archive("s-n1", True, store=store, antigravity_homes=[ag_home], notify=True)
        assert len(notified) == 1
        assert notified[0][0] == "s-n1"
        assert notified[0][1]["status"] == app_archive.DEFERRED

        # Synced with notify=True -> silent
        monkeypatch.setattr(ag_client, "set_archived", lambda *a, **kw: True)
        app_archive.sync_session_archive("s-n1", True, store=store, antigravity_homes=[ag_home], notify=True)
        assert len(notified) == 1
    finally:
        monkeypatch.setattr(app_archive, "_result_listener", None)


def test_a_deepseek_session_is_locked_while_its_lock_file_is(tmp_path) -> None:
    from openprogram.host._platform import locking
    folder = tmp_path / "sessions" / "project" / "s-1"
    folder.mkdir(parents=True)
    with open(folder / "session.lock", "wb") as theirs:
        assert not app_archive._dsh_locked(tmp_path, "s-1")
        locking.whole_file_flock(theirs.fileno(), locking.LOCK_EX)
        assert app_archive._dsh_locked(tmp_path, "s-1")
    assert not app_archive._dsh_locked(tmp_path, "s-1")


def test_antigravity_annotations_sync_title_and_pin_without_launching_closed_app(tmp_path, store, monkeypatch) -> None:
    from openprogram.runtime.harnesses.antigravity import client as ag_client

    ag_home = tmp_path / "antigravity"
    agy_home = tmp_path / "antigravity-cli"
    ag_home.mkdir()
    agy_home.mkdir()

    sent: list[tuple[Path, str, dict]] = []
    running = [True]

    def fake_update(cid: str, annotations: dict, *, app_home=None, timeout=15.0):
        if not running[0]:
            return None
        sent.append((Path(app_home), cid, dict(annotations)))
        return True

    monkeypatch.setattr(ag_client, "update_annotations", fake_update)
    monkeypatch.setattr(ag_client, "running", lambda *a, **kw: pytest.fail("must not launch Antigravity.app"))

    store.create_session(
        "s-ag-ann", "main", title="Renamed", source=ANTIGRAVITY, pinned=True,
        imported_from={"agent": ANTIGRAVITY, "source_id": "conv-ann", "path": str(ag_home / "brain/conv-ann/t.jsonl")},
    )
    [out] = app_archive.sync_antigravity_annotations(
        "s-ag-ann", title="Renamed", pinned=True, store=store, antigravity_homes=[ag_home, agy_home],
    )
    assert out.status == app_archive.SYNCED
    assert sent == [(ag_home, "conv-ann", {"title": "Renamed", "pinned": True})]

    running[0] = False
    [deferred] = app_archive.sync_antigravity_annotations(
        "s-ag-ann", pinned=False, store=store, antigravity_homes=[ag_home, agy_home],
    )
    assert deferred.status == app_archive.DEFERRED

    store.create_session(
        "s-agy-ann", "main", title="CLI", source=ANTIGRAVITY,
        imported_from={"agent": ANTIGRAVITY, "source_id": "conv-cli", "path": str(agy_home / "brain/conv-cli/t.jsonl")},
        harness_threads={"antigravity-harness": {"main": {"thread_id": "conv-cli", "via": "agy"}}},
    )
    [unsupported] = app_archive.sync_antigravity_annotations(
        "s-agy-ann", title="CLI", store=store, antigravity_homes=[ag_home, agy_home],
    )
    assert unsupported.status == app_archive.UNSUPPORTED
