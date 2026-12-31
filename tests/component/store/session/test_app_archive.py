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
    GEMINI_CLI,
    HERMES,
)

_really_open = app_archive.app_open


@pytest.fixture
def store(tmp_path):
    s = SessionStore(tmp_path / "sessions")
    yield s
    s.close()


@pytest.fixture(autouse=True)
def _enable_archive_sync(monkeypatch):
    monkeypatch.setattr(app_archive, "sync_enabled", lambda: True)
    monkeypatch.setattr(app_removals, "in_trash", lambda: set())
    monkeypatch.setattr(app_archive, "app_open", lambda agent: False)
    monkeypatch.setattr(app_archive, "_waits", {})


def _tell(store, sid, archived=None, *, title=None, pinned=None, notify=False, **homes):
    """The person changes it here, and its apps are told."""
    fields = {"archived": archived, "title": title, "pinned": pinned}
    store.update_session(sid, **{name: value for name, value in fields.items() if value is not None})
    app_archive.schedule_sync(sid, archived, title=title, pinned=pinned, store=store)
    return _again(store, sid, notify=notify, **homes)


def _again(store, sid, *, notify=False, **homes):
    with app_archive.Apps(**homes) as apps:
        return app_archive.deliver(sid, apps, store=store, notify=notify)


def _untold(store, sid):
    return app_removals.untold(store.get_session(sid))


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
    servers = []

    class FakeServer:
        def __init__(self):
            self.closed = False
            servers.append(self)

        def request(self, method, params=None, **_kwargs):
            calls.append((method, params))
            if method == "thread/name/set":
                return {}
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
    outcomes = _tell(store, "s-codex", True, codex_home=codex_home)
    assert all(o.status == app_archive.SYNCED for o in outcomes)
    assert calls == [
        ("thread/archive", {"threadId": "th-1"}),
        ("thread/archive", {"threadId": "th-2"}),
    ]
    assert [server.closed for server in servers] == [True]      # one for all of them
    row = store.get_session("s-codex")
    assert app_removals.untold(row) == {}
    assert row["imported_from"][app_removals.FLAG] is True

    con = sqlite3.connect(str(catalog_db))
    assert con.execute("SELECT COUNT(*) FROM local_thread_catalog").fetchone()[0] == 0
    con.close()

    # Idempotent when already archived
    calls.clear()
    outcomes = _tell(store, "s-codex", True, codex_home=codex_home)
    assert all(o.status == app_archive.SYNCED for o in outcomes)
    assert calls == []

    # Unarchive propagates and clears archived_in_app
    outcomes = _tell(store, "s-codex", False, codex_home=codex_home)
    assert all(o.status == app_archive.SYNCED for o in outcomes)
    assert calls == [
        ("thread/unarchive", {"threadId": "th-1"}),
        ("thread/unarchive", {"threadId": "th-2"}),
    ]
    assert app_removals.FLAG not in store.get_session("s-codex")["imported_from"]

    # A new name goes there too.
    calls.clear()
    _tell(store, "s-codex", title="Renamed", codex_home=codex_home)
    assert calls == [("thread/name/set", {"threadId": tid, "name": "Renamed"}) for tid in ("th-1", "th-2")]
    assert _untold(store, "s-codex") == {}


def test_codex_waits_while_the_thread_is_locked(tmp_path, store, monkeypatch) -> None:
    from openprogram.state.store.session.external_import import codex_threads

    codex_home = tmp_path / "codex"
    _make_codex_db(codex_home, {"th-locked": 0})
    monkeypatch.setattr(codex_threads, "locked_ids", lambda _h: {"th-locked"})

    store.create_session(
        "s-locked", "main", title="Codex", source=CODEX, archived=True,
        imported_from={"agent": CODEX, "source_id": "th-locked"},
    )
    [outcome] = _tell(store, "s-locked", True, codex_home=codex_home)
    assert (outcome.status, outcome.until) == (app_archive.WAITING, app_archive.REPLY)
    assert _untold(store, "s-locked") == {"archived": True}


# -- Antigravity -------------------------------------------------------------

def test_antigravity_app_archives_when_running_defers_when_closed_and_skips_agy(tmp_path, store, monkeypatch) -> None:
    from openprogram.runtime.harnesses.antigravity import client as ag_client

    ag_home = tmp_path / "antigravity"
    agy_home = tmp_path / "antigravity-cli"
    ag_home.mkdir()
    agy_home.mkdir()

    posted: list[tuple[Path, str, bool]] = []
    running = [True]

    def fake_update(cid: str, annotations: dict, *, app_home=None, timeout=15.0):
        if not running[0]:
            return None
        posted.append((Path(app_home), cid, annotations["archived"]))
        return True

    monkeypatch.setattr(ag_client, "update_annotations", fake_update)
    monkeypatch.setattr(ag_client, "hub", lambda app_home=None: (4242, "tok") if running[0] else None)
    monkeypatch.setattr(ag_client, "running", lambda *a, **kw: pytest.fail("must not launch Antigravity.app"))

    # 1. Antigravity App running -> synced immediately
    store.create_session(
        "s-ag", "main", title="AG", source=ANTIGRAVITY, archived=True,
        imported_from={"agent": ANTIGRAVITY, "source_id": "conv-app", "path": str(ag_home / "brain/conv-app/t.jsonl")},
    )
    [outcome] = _tell(store, "s-ag", True, antigravity_homes=[ag_home, agy_home])
    assert outcome.status == app_archive.SYNCED
    assert posted == [(ag_home, "conv-app", True)]

    # 2. Antigravity App closed -> deferred, never launches app
    running[0] = False
    [outcome] = _tell(store, "s-ag", False, antigravity_homes=[ag_home, agy_home])
    assert (outcome.status, outcome.until) == (app_archive.WAITING, app_archive.OPEN)
    kept = store.get_session("s-ag")[app_removals.TELLS]
    assert _untold(store, "s-ag") == {"archived": False}

    # 3. However often it is looked at, a closed app uses up no tries; once it is open it is told
    monkeypatch.setattr(app_archive, "_enqueue", lambda sids, **_kw: [
        _again(store, sid, antigravity_homes=[ag_home, agy_home]) for sid in sids])
    for _ in range(30):
        assert app_archive.retry_pending(store) == []
        _again(store, "s-ag", antigravity_homes=[ag_home, agy_home])
    assert store.get_session("s-ag")[app_removals.TELLS] == kept
    running[0] = True
    assert app_archive.retry_pending(store) == ["s-ag"]
    assert posted[-1] == (ag_home, "conv-app", False)
    assert _untold(store, "s-ag") == {}

    # 4. agy CLI session -> unsupported
    store.create_session(
        "s-agy", "main", title="agy", source=ANTIGRAVITY, archived=True,
        imported_from={"agent": ANTIGRAVITY, "source_id": "conv-agy", "path": str(agy_home / "brain/conv-agy/t.jsonl")},
        harness_threads={"antigravity-harness": {"main": {"thread_id": "conv-agy", "via": "agy"}}},
    )
    assert _tell(store, "s-agy", True, antigravity_homes=[ag_home, agy_home]) == []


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
    [outcome] = _tell(store, "s-cc-app", True, claude_app=claude_app, claude_homes=[claude_home])
    assert outcome.status == app_archive.SYNCED
    assert json.loads(meta_path.read_text())["isArchived"] is True

    # Active in registry -> deferred
    reg_dir = claude_home / "sessions"
    reg_dir.mkdir(parents=True)
    (reg_dir / f"{os.getpid()}.json").write_text(json.dumps({"pid": os.getpid(), "sessionId": "cc-desktop"}))
    [outcome] = _tell(store, "s-cc-app", False, claude_app=claude_app, claude_homes=[claude_home])
    assert (outcome.status, outcome.until) == (app_archive.WAITING, app_archive.REPLY)
    assert json.loads(meta_path.read_text())["isArchived"] is True

    # CLI session -> unsupported and transcript untouched
    store.create_session(
        "s-cc-cli", "main", title="CLI", source=CLAUDE_CODE, archived=True,
        imported_from={"agent": CLAUDE_CODE, "source_id": "cc-cli", "path": str(cli_transcript)},
    )
    [outcome] = _tell(store, "s-cc-cli", True, claude_app=claude_app, claude_homes=[claude_home])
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
    [outcome] = _tell(store, "s-dsh", True, dsh_home=dsh_home)
    assert outcome.status == app_archive.SYNCED
    data = json.loads(ws_path.read_text())
    assert data["global"]["archivedSessionIds"] == ["dsh-1"]
    assert data["tables"]["workspaces"]["ws-1"]["sessionIds"] == ["dsh-1"]

    [outcome] = _tell(store, "s-dsh", False, dsh_home=dsh_home)
    assert outcome.status == app_archive.SYNCED
    assert json.loads(ws_path.read_text())["global"]["archivedSessionIds"] == []

    # ACP-only session: the app does not have it
    store.create_session(
        "s-dsh-acp", "main", title="ACP", archived=True,
        harness_threads={"deepseek-harness": {"main": {"thread_id": "dsh-acp-only"}}},
    )
    [outcome] = _tell(store, "s-dsh-acp", True, dsh_home=dsh_home)
    assert outcome.status == app_archive.ABSENT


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
    for sid, agent in (("s-cur", CURSOR), ("s-her", HERMES), ("s-gem", GEMINI_CLI)):
        store.create_session(
            sid, "main", title=sid, archived=True,
            imported_from={"agent": agent, "source_id": f"{sid}-ext"},
        )
        assert _tell(store, sid, True) == [] and _untold(store, sid) == {}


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

    # User unarchives in OpenProgram while Antigravity App is closed: what the app shows archives nothing.
    monkeypatch.setattr(ag_client, "update_annotations", lambda *a, **kw: None)
    _tell(store, "s-pp", False, antigravity_homes=[ag_home])
    assert _untold(store, "s-pp") == {"archived": False}
    assert app_removals.follow(store, {ANTIGRAVITY: lambda _id, _e: True}) == set()
    assert store.get_session("s-pp")["archived"] is False


def test_what_was_read_of_an_app_before_it_was_told_changes_nothing_here(store) -> None:
    store.create_session("s-1", "main", title="Codex", source=CODEX, archived=False,
                         imported_from={"agent": CODEX, "source_id": "th-1"},
                         **{app_removals.TELLS: {"updated_at": 100.0}})
    put_entry(store, "s-1", CODEX, "th-1", {"turns": 1})
    still_archived = {CODEX: lambda _id, _e: True}
    assert app_removals.follow(store, still_archived, {CODEX: 99.0}) == set()
    assert app_removals.follow(store, still_archived, {CODEX: 101.0}) == {"s-1"}


@pytest.mark.parametrize("others", [
    {"harness_threads": {"hermes-harness": {"main": {"thread_id": "h-1"}}}},
    {"harness_threads": {"codex-harness": {"main": {"thread_id": "th-1", "left_threads": ["th-old"]}}}},
])
def test_one_archived_here_stays_archived_whatever_else_shows_it(tmp_path, store, monkeypatch, others) -> None:
    told = []
    monkeypatch.setattr(app_archive.Apps, "_codex", lambda self, target, changes: (
        told.append(target.source_id), app_archive.Outcome(app_archive.SYNCED))[1])
    store.create_session("s-1", "main", title="Codex", source=CODEX,
                         imported_from={"agent": CODEX, "source_id": "th-1"}, **others)
    for agent, thread in ((CODEX, "th-1"), (CODEX, "th-old"), (HERMES, "h-1")):
        put_entry(store, "s-1", agent, thread, {"turns": 1})
    _tell(store, "s-1", True)
    shows = {CODEX: lambda one, _e: one in told, HERMES: lambda _one, _e: False if "hermes-harness" in str(others) else None}
    for _ in range(2):
        app_removals.follow(store, shows)
        assert store.get_session("s-1")["archived"] is True


@pytest.mark.parametrize("agent", [CLAUDE_CODE, DEEPSEEK_HARNESS])
def test_an_open_app_is_not_written_over_and_is_told_the_moment_it_closes(tmp_path, store, monkeypatch, agent) -> None:
    claude = tmp_path / "Claude" / "claude-code-sessions" / "acct" / "org" / "local_1.json"
    dsh = tmp_path / "dsh" / "storages" / "workspace.json"
    kept = {claude: {"cliSessionId": "one", "title": "Fix", "isArchived": False},
            dsh: {"global": {}, "tables": {"workspaces": {"w": {"sessionIds": ["one"]}}}}}
    for path, content in kept.items():
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps(content))
    homes = {"claude_app": tmp_path / "Claude", "claude_homes": [], "dsh_home": tmp_path / "dsh"}
    opened = [True]
    monkeypatch.setattr(app_archive, "app_open", lambda agent: opened[0])
    monkeypatch.setattr(app_archive, "_enqueue", lambda sids, **_kw: [_again(store, sid, **homes) for sid in sids])
    store.create_session("s-1", "main", title="Fix", imported_from={"agent": agent, "source_id": "one"})
    heard = []
    monkeypatch.setattr(app_archive, "_result_listener", lambda sid, state: heard.append((sid, state)))
    [outcome] = _tell(store, "s-1", True, title="Done", notify=True, **homes)
    assert (outcome.status, outcome.until) == (app_archive.WAITING, app_archive.CLOSED)
    assert [(state["until"], state["app"]) for _, state in heard] == [
        ("app_closed", "Claude" if agent == CLAUDE_CODE else "DeepSeek Harness")]
    assert app_archive.retry_pending(store) == []
    assert {path: json.loads(path.read_text()) for path in kept} == kept
    opened[0] = False
    app_archive._on_closed((agent,))
    if agent == CLAUDE_CODE:
        assert json.loads(claude.read_text()) == {"cliSessionId": "one", "title": "Done", "isArchived": True}
    else:
        assert json.loads(dsh.read_text()) == {**kept[dsh], "global": {"archivedSessionIds": ["one"]}}
    assert _untold(store, "s-1") == {} and len(heard) == 1


def test_an_app_that_cannot_be_looked_for_counts_as_open(monkeypatch) -> None:
    import subprocess
    from openprogram.models.gateway.agents import running
    monkeypatch.setattr(running.sys, "platform", "darwin")
    monkeypatch.setattr(running, "app_bundles", lambda _app: [Path("/Applications/Claude.app")])
    monkeypatch.setattr(running, "_executable", lambda bundle: bundle / "Contents/MacOS/Claude")
    for code, opened in ((1, False), (3, True)):
        monkeypatch.setattr(app_archive, "_asked_open", {})
        monkeypatch.setattr(subprocess, "run", lambda *a, code=code, **_k: subprocess.CompletedProcess(a, code, "", ""))
        assert _really_open(CLAUDE_CODE) is opened


def test_sync_disabled_and_trash_skipped(tmp_path, store, monkeypatch) -> None:
    monkeypatch.setattr(app_archive, "sync_enabled", lambda: False)
    store.create_session(
        "s-off", "main", title="Off", source=CODEX, archived=True,
        imported_from={"agent": CODEX, "source_id": "th-off"},
    )
    assert _tell(store, "s-off", True, codex_home=tmp_path / "codex") == []

    monkeypatch.setattr(app_archive, "sync_enabled", lambda: True)
    monkeypatch.setattr(app_removals, "in_trash", lambda: {f"{CODEX}:th-trashed"})
    store.create_session(
        "s-trash", "main", title="Trash", source=CODEX, archived=True,
        imported_from={"agent": CODEX, "source_id": "th-trashed"},
    )
    assert app_archive.resolve_targets(store.get_session("s-trash")) == []


def test_an_error_is_tried_again_and_then_given_up_and_said(store, monkeypatch) -> None:
    def broken(self, target, changes):
        raise RuntimeError("no such call")

    monkeypatch.setattr(app_archive.Apps, "_codex", broken)
    heard = []
    monkeypatch.setattr(app_archive, "_result_listener", lambda sid, state: heard.append(state["status"]))
    store.create_session("s-1", "main", title="One", imported_from={"agent": CODEX, "source_id": "th-1"})
    _tell(store, "s-1", True, notify=True)
    for tried in range(1, app_archive.MAX_TRIES):
        assert _untold(store, "s-1") == {"archived": True} and heard == [], tried
        _again(store, "s-1")
    assert _untold(store, "s-1") == {} and heard == [app_archive.FAILED]
    assert store.get_session("s-1")["archived"] is True


def test_one_its_app_no_longer_has_stays_as_the_person_put_it(store) -> None:
    store.create_session("s-1", "main", title="One", imported_from={"agent": CURSOR, "source_id": "c-1"})
    put_entry(store, "s-1", CURSOR, "c-1", {"turns": 1})
    _tell(store, "s-1", True)
    gone = {CURSOR: lambda _id, _e: True}
    assert app_removals.follow(store, gone) == set()
    _tell(store, "s-1", False)
    assert app_removals.follow(store, gone) == set()
    assert store.get_session("s-1")["archived"] is False
    # Archived again before the app was looked at, which shows it after all.
    _tell(store, "s-1", True)
    assert app_removals.follow(store, {CURSOR: lambda _id, _e: False}) == set()
    assert store.get_session("s-1")["archived"] is True


def test_what_an_earlier_version_gave_up_on_is_told_after_all(store, monkeypatch) -> None:
    kept = {"desired": True, "status": "deferred", "tries": 20, "updated_at": 1.0}
    assert app_removals.untold({app_removals.TELLS: kept}) == {"archived": True}
    assert app_removals.untold({app_removals.TELLS: {**kept, "status": "synced"}}) == {}
    # Its tries are not counted on.
    monkeypatch.setattr(app_archive.Apps, "_codex", lambda *_a: app_archive.Outcome(app_archive.FAILED, "busy"))
    store.create_session("s-1", "main", title="One", archived=True, imported_from={"agent": CODEX, "source_id": "th-1"},
                         **{app_removals.TELLS: kept})
    _again(store, "s-1")
    assert store.get_session("s-1")[app_removals.TELLS]["tries"] == 1 and _untold(store, "s-1") == {"archived": True}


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
    [out] = _tell(store, "s-ag-ann", title="Renamed", pinned=True, antigravity_homes=[ag_home, agy_home])
    assert out.status == app_archive.SYNCED
    assert sent == [(ag_home, "conv-ann", {"title": "Renamed", "pinned": True})]

    running[0] = False
    [deferred] = _tell(store, "s-ag-ann", pinned=False, antigravity_homes=[ag_home, agy_home])
    assert deferred.status == app_archive.WAITING
    assert _untold(store, "s-ag-ann") == {"pinned": False}

    store.create_session(
        "s-agy-ann", "main", title="CLI", source=ANTIGRAVITY,
        imported_from={"agent": ANTIGRAVITY, "source_id": "conv-cli", "path": str(agy_home / "brain/conv-cli/t.jsonl")},
        harness_threads={"antigravity-harness": {"main": {"thread_id": "conv-cli", "via": "agy"}}},
    )
    assert _tell(store, "s-agy-ann", title="CLI", antigravity_homes=[ag_home, agy_home]) == []
