"""Codex project sync and canonical title sync across state DB, global state, catalog DB, and live loop."""
from __future__ import annotations

import asyncio
import json
import os
import sqlite3
from pathlib import Path
from types import SimpleNamespace

import pytest

from openprogram.interfaces.server import server
from openprogram.interfaces.server.websocket_actions import session as ws_session
from openprogram.runtime.conversation.turn_runtime import titles
from openprogram.state.store import SessionStore
from openprogram.state.store.project import project_store
from openprogram.state.store.session.external_import import (
    bring,
    codex as codex_reader,
    codex_sync,
    codex_threads,
    placing,
    reading,
    service,
)
from openprogram.state.store.session.external_import.app_files import AppFiles, Kind
from openprogram.state.store.session.external_import.live import Follower
from openprogram.state.store.session.external_import.model import CODEX

THREAD_COLUMNS = (
    "id TEXT PRIMARY KEY, rollout_path TEXT, cwd TEXT, title TEXT, name TEXT, model TEXT,"
    " model_provider TEXT, updated_at INTEGER, updated_at_ms INTEGER, source TEXT,"
    " originator TEXT, archived INTEGER, has_user_event INTEGER, project_id TEXT"
)


def _turn(turn_id: str, ask: str, answer: str, minute: int = 1) -> list[dict]:
    ts = f"2026-10-02T09:{minute:02d}:00Z"
    return [
        {"type": "event_msg", "timestamp": ts, "payload": {"type": "task_started", "turn_id": turn_id}},
        {"type": "turn_context", "timestamp": ts, "payload": {"turn_id": turn_id, "model": "gpt-test"}},
        {"type": "response_item", "timestamp": ts, "payload": {
            "type": "message", "role": "user", "content": [{"type": "input_text", "text": ask}]}},
        {"type": "response_item", "timestamp": ts, "payload": {
            "type": "message", "role": "assistant", "content": [{"type": "output_text", "text": answer}]}},
    ]


class FullCodexHome:
    """Isolated Codex home with state_5.sqlite, .codex-global-state.sqlite, sqlite/codex.db, and session_index.jsonl."""

    def __init__(self, home: Path) -> None:
        self.home = home
        self.home.mkdir(parents=True, exist_ok=True)
        self.state_db = home / "state_5.sqlite"
        self.global_db = home / ".codex-global-state.sqlite"
        self.catalog_db = home / "sqlite" / "codex.db"
        self.index_path = home / "session_index.jsonl"
        with sqlite3.connect(self.state_db) as con:
            con.execute(f"CREATE TABLE threads ({THREAD_COLUMNS})")
            con.execute(
                "CREATE TABLE projects (id TEXT PRIMARY KEY, name TEXT NOT NULL, metadata TEXT NOT NULL DEFAULT '{}',"
                " position INTEGER NOT NULL DEFAULT 0, created_at_ms INTEGER NOT NULL DEFAULT 0,"
                " updated_at_ms INTEGER NOT NULL DEFAULT 0)"
            )
            con.execute(
                "CREATE TABLE project_roots (project_id TEXT NOT NULL, position INTEGER NOT NULL,"
                " path TEXT NOT NULL, PRIMARY KEY (project_id, position))"
            )
            con.execute(
                "CREATE TABLE project_idempotency_keys (key TEXT PRIMARY KEY, project_id TEXT NOT NULL,"
                " created_at_ms INTEGER NOT NULL DEFAULT 0)"
            )
        with sqlite3.connect(self.global_db) as con:
            con.execute(
                "CREATE TABLE settings (scope TEXT NOT NULL, key TEXT NOT NULL, value TEXT NOT NULL,"
                " PRIMARY KEY (scope, key)) WITHOUT ROWID"
            )
        self.catalog_db.parent.mkdir(parents=True, exist_ok=True)
        with sqlite3.connect(self.catalog_db) as con:
            con.execute("CREATE TABLE local_thread_catalog_hosts (host_id TEXT PRIMARY KEY, host_kind TEXT NOT NULL)")
            con.execute(
                "CREATE TABLE local_thread_catalog (host_id TEXT NOT NULL, thread_id TEXT NOT NULL,"
                " display_title TEXT NOT NULL, cwd TEXT, project_id TEXT,"
                " missing_candidate INTEGER NOT NULL DEFAULT 0,"
                " pending_observed_title INTEGER NOT NULL DEFAULT 0,"
                " PRIMARY KEY (host_id, thread_id))"
            )
            con.execute("INSERT INTO local_thread_catalog_hosts VALUES ('local', 'local')")
            con.execute("INSERT INTO local_thread_catalog_hosts VALUES ('chatgpt:acct', 'chatgpt')")

    def add_project(
        self,
        project_id: str,
        name: str,
        roots: list[str],
        *,
        position: int = 0,
        legacy_id: str | None = None,
    ) -> None:
        with sqlite3.connect(self.state_db) as con:
            con.execute(
                "INSERT OR REPLACE INTO projects (id, name, position) VALUES (?, ?, ?)",
                (project_id, name, position),
            )
            con.execute("DELETE FROM project_roots WHERE project_id = ?", (project_id,))
            for pos, root in enumerate(roots):
                con.execute("INSERT INTO project_roots (project_id, position, path) VALUES (?, ?, ?)",
                            (project_id, pos, root))
            if legacy_id:
                con.execute("INSERT OR REPLACE INTO project_idempotency_keys (key, project_id) VALUES (?, ?)",
                            (legacy_id, project_id))

    def set_global_setting(self, key: str, value: object) -> None:
        with sqlite3.connect(self.global_db) as con:
            con.execute(
                "INSERT OR REPLACE INTO settings (scope, key, value) VALUES ('global', ?, ?)",
                (key, json.dumps(value, ensure_ascii=False)),
            )

    def add_catalog_row(
        self,
        thread_id: str,
        display_title: str,
        *,
        host_id: str = "local",
        cwd: str | None = None,
        project_id: str | None = None,
        missing_candidate: int = 0,
        pending_observed_title: int = 0,
    ) -> None:
        with sqlite3.connect(self.catalog_db) as con:
            con.execute(
                "INSERT OR REPLACE INTO local_thread_catalog VALUES (?, ?, ?, ?, ?, ?, ?)",
                (host_id, thread_id, display_title, cwd, project_id, missing_candidate, pending_observed_title),
            )

    def append_index_title(self, thread_id: str, thread_name: str) -> None:
        with open(self.index_path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"id": thread_id, "thread_name": thread_name}, ensure_ascii=False) + "\n")

    def add_thread(
        self,
        thread_id: str,
        turns: list[list[dict]],
        *,
        cwd: str,
        title: str = "",
        name: str | None = None,
        project_id: str | None = None,
        source: str = "vscode",
        originator: str = "Codex Desktop",
        updated: int = 1000,
        archived: int = 0,
    ) -> Path:
        path = self.home / "sessions" / f"rollout-{thread_id}.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        records = [{"type": "session_meta", "timestamp": "2026-10-02T09:00:00Z",
                    "payload": {"id": thread_id, "cwd": cwd, "originator": originator}}]
        records += [r for turn in turns for r in turn]
        path.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in records), encoding="utf-8")
        os.utime(path, (updated, updated))
        with sqlite3.connect(self.state_db) as con:
            con.execute(
                "INSERT OR REPLACE INTO threads VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (thread_id, str(path), cwd, title or f"Prompt {thread_id}", name, "gpt-test", "openai",
                 updated, updated * 1000, source, originator, archived, 1, project_id),
            )
        return path


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Isolated OpenProgram state dir, SessionStore, and fake home dir."""
    state = tmp_path / "op-state"
    state.mkdir()
    monkeypatch.setattr("openprogram.state.paths.get_state_dir", lambda: state)
    store = SessionStore(state / "projects")
    monkeypatch.setattr("openprogram.state.store.session.session_store.default_store", lambda: store)
    monkeypatch.setattr("openprogram.runtime.context.session_database.default_db", lambda: store)
    monkeypatch.setattr(service, "_default_agent_id", lambda: "main")
    codex_home = FullCodexHome(tmp_path / "codex-home")
    monkeypatch.setenv("CODEX_HOME", str(codex_home.home))
    # Temp dirs live under tempfile.gettempdir(), so allow workspace folders under tmp_path/workspaces.
    ws_root = (tmp_path / "workspaces").resolve()
    ws_root.mkdir()
    real_chat_folder = placing._chat_folder

    def _chat_folder(cwd: str) -> bool:
        try:
            target = Path(cwd).expanduser().resolve()
        except (OSError, RuntimeError):
            return True
        if target == ws_root or ws_root in target.parents:
            return False
        return real_chat_folder(cwd)

    monkeypatch.setattr(placing, "_chat_folder", _chat_folder)
    yield SimpleNamespace(store=store, codex=codex_home, ws=ws_root, tmp=tmp_path)
    store.close()


# ---------------------------------------------------------------------------
# Problem 1: Codex project sync & placement reconciliation
# ---------------------------------------------------------------------------


def test_codex_multi_root_project_and_legacy_assignment_sync(env) -> None:
    root_primary = env.ws / "Job Seeking"
    root_secondary = env.ws / "Personal"
    idle_project = env.ws / "Research-Wiki"
    for d in (root_primary, root_secondary, idle_project):
        d.mkdir()

    env.codex.add_project(
        "proj-job", "Job Seeking", [str(root_primary), str(root_secondary)],
        position=0, legacy_id="legacy-job",
    )
    env.codex.add_project("proj-wiki", "Research-Wiki", [str(idle_project)], position=1)
    env.codex.set_global_setting(
        "app-server-project-id-by-legacy-project-id-by-host",
        {f"local:{env.codex.home}": {"legacy-job": "proj-job"}},
    )
    env.codex.set_global_setting(
        "thread-project-assignments",
        {"t-secondary": {"projectKind": "local", "projectId": "legacy-job"}},
    )
    # Thread's cwd is in the secondary root, but Codex assigns it to Job Seeking.
    env.codex.add_thread(
        "t-secondary", [_turn("u1", "Update resume", "Done.")],
        cwd=str(root_secondary), name="Update resume",
    )

    [result] = codex_sync.sync(home=env.codex.home, store=env.store, agent_id="main")
    sid = result["session_id"]

    # Session joins Job Seeking (primary root), NOT a separate Personal project.
    proj = project_store.project_for_session(sid)
    assert proj is not None
    assert proj.name == "Job Seeking"
    assert Path(proj.path).resolve() == root_primary.resolve()
    assert str(root_secondary.resolve()) in proj.source_folders

    # Even the 0-thread Codex project Research-Wiki was synced into OpenProgram.
    wiki = next((p for p in project_store.list_projects() if Path(p.path).resolve() == idle_project.resolve()), None)
    assert wiki is not None and wiki.name == "Research-Wiki"


def test_codex_stale_cwd_reconciles_from_default_using_codex_project_roots(env) -> None:
    real_dir = env.ws / "Dropbox" / "LLM Agent Memory"
    real_dir.mkdir(parents=True)
    stale_dir = env.ws / "OldDocuments" / "LLM Agent Memory"  # does not exist

    # First sync without Codex project metadata -> lands in default with placed=True, cwd=stale_dir.
    env.codex.add_thread(
        "t-stale", [_turn("u1", "Check surge config", "Fixed.")],
        cwd=str(stale_dir), name="Check surge config",
    )
    [created] = codex_sync.sync(home=env.codex.home, store=env.store, agent_id="main")
    sid = created["session_id"]
    before = project_store.project_for_session(sid)
    assert before is None or before.is_default

    # Simulate legacy imported_from (no external_project or placed_project_id).
    row = env.store.get_session(sid)
    legacy_imp = {k: v for k, v in row["imported_from"].items() if k not in ("external_project", "placed_project_id")}
    env.store.update_session(sid, imported_from={**legacy_imp, "placed": True, "cwd": str(stale_dir)})

    # Now Codex Desktop's project metadata points LLM Agent Memory at the moved Dropbox root.
    env.codex.add_project("proj-mem", "LLM Agent Memory", [str(real_dir)], legacy_id="legacy-mem")
    env.codex.set_global_setting(
        "thread-project-assignments",
        {"t-stale": {"projectKind": "local", "projectId": "legacy-mem"}},
    )

    [reconciled] = codex_sync.sync(home=env.codex.home, store=env.store, agent_id="main")
    assert reconciled["session_id"] == sid and reconciled.get("placed") is True
    after = project_store.project_for_session(sid)
    assert after is not None and Path(after.path).resolve() == real_dir.resolve()

    # Subsequent unchanged sync writes nothing and returns [].
    assert codex_sync.sync(home=env.codex.home, store=env.store, agent_id="main") == []


def test_codex_missing_roots_reconnect_by_unique_name_and_refuse_ambiguous(env) -> None:
    moved_aml = env.ws / "Projects" / "AML-CityU.github.io"
    moved_aml.mkdir(parents=True)
    aml_proj = project_store.resolve_project(moved_aml)

    # Create two distinct OP projects sharing the exact same name "Duplicate".
    dup1 = env.ws / "a" / "Duplicate"
    dup2 = env.ws / "b" / "Duplicate"
    dup1.mkdir(parents=True)
    dup2.mkdir(parents=True)
    project_store.resolve_project(dup1)
    project_store.resolve_project(dup2)

    env.codex.add_project("p-aml", "AML-CityU.github.io", [str(env.ws / "Gone" / "AML-CityU.github.io")],
                          legacy_id="local-aml")
    env.codex.add_project("p-dup", "Duplicate", [str(env.ws / "Gone" / "Duplicate")], legacy_id="local-dup")
    # Thread t-aml comes via sidebar-project-thread-orders (not thread-project-assignments).
    env.codex.set_global_setting("sidebar-project-thread-orders", {"local-aml": {"threadIds": ["t-aml"]}})
    env.codex.set_global_setting(
        "thread-project-assignments",
        {"t-dup": {"projectKind": "local", "projectId": "local-dup"}},
    )
    env.codex.add_thread("t-aml", [_turn("u1", "Fix homepage", "Done.")],
                         cwd=str(env.ws / "Gone" / "AML-CityU.github.io"), name="Fix homepage")
    env.codex.add_thread("t-dup", [_turn("u1", "Ambiguous", "Done.")],
                         cwd=str(env.ws / "Gone" / "Duplicate"), name="Ambiguous")

    results = {r["source_id"]: r["session_id"] for r in codex_sync.sync(home=env.codex.home, store=env.store, agent_id="main")}
    assert project_store.project_for_session(results["t-aml"]).id == aml_proj.id
    dup_placed = project_store.project_for_session(results["t-dup"])
    assert dup_placed is None or dup_placed.is_default


def test_codex_home_project_and_projectless_threads_stay_in_default_without_hijacking_subdirs(env) -> None:
    home_dir = Path.home().resolve()
    real_subdir = env.ws / "IndependentRepo"
    real_subdir.mkdir()

    env.codex.add_project("proj-home", home_dir.name, [str(home_dir)], legacy_id="legacy-home")
    env.codex.set_global_setting(
        "thread-project-assignments",
        {"t-home": {"projectKind": "local", "projectId": "legacy-home"}},
    )
    env.codex.set_global_setting("projectless-thread-ids", ["t-projectless"])
    # Stale sidebar order for a projectless thread must NOT override projectless-thread-ids.
    env.codex.set_global_setting("sidebar-project-thread-orders", {"legacy-home": {"threadIds": ["t-projectless"]}})

    env.codex.add_thread("t-home", [_turn("u1", "hello", "hi")], cwd=str(home_dir), name="Home chat")
    env.codex.add_thread("t-projectless", [_turn("u1", "ad-hoc", "ok")], cwd=str(real_subdir), name="Ad-hoc chat")
    env.codex.add_thread("t-cli", [_turn("u1", "build", "built")], cwd=str(real_subdir), source="cli", name="CLI chat")

    results = {r["source_id"]: r["session_id"] for r in codex_sync.sync(home=env.codex.home, store=env.store, agent_id="main")}
    for tid in ("t-home", "t-projectless"):
        placed = project_store.project_for_session(results[tid])
        assert placed is None or placed.is_default
    cli_proj = project_store.project_for_session(results["t-cli"])
    assert cli_proj is not None and Path(cli_proj.path).resolve() == real_subdir.resolve()


def test_codex_worktree_resolves_to_main_repo_and_dangling_worktree_stays_default(env) -> None:
    main_repo = env.ws / "OpenProgram"
    git_wt_dir = main_repo / ".git" / "worktrees" / "feat-a"
    git_wt_dir.mkdir(parents=True)
    (git_wt_dir / "commondir").write_text("../..\n", encoding="utf-8")

    # Active worktree under <codex_home>/worktrees/
    active_wt = env.codex.home / "worktrees" / "feat-a" / "OpenProgram"
    active_wt.mkdir(parents=True)
    (active_wt / ".git").write_text(f"gitdir: {git_wt_dir}\n", encoding="utf-8")

    # Dangling / non-git directory under <codex_home>/worktrees/
    dangling_wt = env.codex.home / "worktrees" / "orphan" / "evidence"
    dangling_wt.mkdir(parents=True)

    env.codex.add_thread("t-wt-active", [_turn("u1", "worktree task", "done")], cwd=str(active_wt), name="WT active")
    env.codex.add_thread("t-wt-dangling", [_turn("u1", "scratch", "done")], cwd=str(dangling_wt), name="WT dangling")

    results = {r["source_id"]: r["session_id"] for r in codex_sync.sync(home=env.codex.home, store=env.store, agent_id="main")}
    active_proj = project_store.project_for_session(results["t-wt-active"])
    assert active_proj is not None and Path(active_proj.path).resolve() == main_repo.resolve()

    dangling_proj = project_store.project_for_session(results["t-wt-dangling"])
    assert dangling_proj is None or dangling_proj.is_default
    assert not any("worktrees" in (p.path or "") for p in project_store.list_projects())


def test_codex_live_reassignment_follows_app_but_respects_manual_move_and_hidden_project(env) -> None:
    dir_a = env.ws / "Alpha"
    dir_b = env.ws / "Beta"
    dir_manual = env.ws / "Manual"
    dir_hidden = env.ws / "Hidden"
    for d in (dir_a, dir_b, dir_manual, dir_hidden):
        d.mkdir()
    proj_manual = project_store.resolve_project(dir_manual)
    proj_hidden = project_store.resolve_project(dir_hidden)
    project_store.set_project_hidden(proj_hidden.id, True)

    env.codex.add_project("pa", "Alpha", [str(dir_a)], legacy_id="la")
    env.codex.add_project("pb", "Beta", [str(dir_b)], legacy_id="lb")
    env.codex.add_project("ph", "Hidden", [str(dir_hidden)], legacy_id="lh")
    env.codex.set_global_setting("thread-project-assignments", {
        "t-follow": {"projectKind": "local", "projectId": "la"},
        "t-manual": {"projectKind": "local", "projectId": "la"},
        "t-hidden": {"projectKind": "local", "projectId": "lh"},
        "t-remote": {"projectKind": "remote", "projectId": "lb"},
    })
    env.codex.add_thread("t-follow", [_turn("u1", "q1", "a1")], cwd=str(dir_a), name="Follow me")
    env.codex.add_thread("t-manual", [_turn("u1", "q2", "a2")], cwd=str(dir_a), name="Manual move")
    env.codex.add_thread("t-hidden", [_turn("u1", "q3", "a3")], cwd=str(dir_hidden), name="Hidden proj")
    env.codex.add_thread("t-remote", [_turn("u1", "q4", "a4")], cwd=str(env.ws / "GoneRemote"), name="Remote proj")

    follower = Follower(
        claude_homes=[], claude_app=env.tmp / "Claude", dsh_home=env.tmp / "dsh",
        codex_home=env.codex.home, antigravity_homes=[], cursor_homes=[], hermes_homes=[],
        store=env.store,
    )
    changed, _ = follower.wake(everything=True)
    assert changed is True and follower.projects_changed is True

    by_src = {
        env.store.get_session(r["id"])["imported_from"]["source_id"]: r["id"]
        for r in env.store.list_sessions(limit=20)
    }
    assert project_store.project_for_session(by_src["t-follow"]).name == "Alpha"
    assert project_store.project_for_session(by_src["t-manual"]).name == "Alpha"
    # Hidden project is NEVER resurrected; session stays in default.
    assert project_store.get_project(proj_hidden.id).hidden is True
    hidden_proj = project_store.project_for_session(by_src["t-hidden"])
    assert hidden_proj is None or hidden_proj.is_default
    # Remote projectKind is ignored.
    remote_proj = project_store.project_for_session(by_src["t-remote"])
    assert remote_proj is None or remote_proj.is_default

    # User manually moves t-manual into Manual in OpenProgram.
    env.store.move_session(by_src["t-manual"], proj_manual.id)

    # In Codex Desktop, user drags BOTH t-follow and t-manual to Beta (rollout untouched!).
    env.codex.set_global_setting("thread-project-assignments", {
        "t-follow": {"projectKind": "local", "projectId": "lb"},
        "t-manual": {"projectKind": "local", "projectId": "lb"},
        "t-hidden": {"projectKind": "local", "projectId": "lh"},
    })
    st = env.codex.global_db.stat()
    os.utime(env.codex.global_db, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000_000))
    follower._listed_at.clear()
    changed, _ = follower.wake(paths=[str(env.codex.global_db)])
    assert changed is True and follower.projects_changed is True
    assert project_store.project_for_session(by_src["t-follow"]).name == "Beta"
    assert project_store.project_for_session(by_src["t-manual"]).id == proj_manual.id

    # Now user drags t-follow out to projectless in Codex Desktop -> follows back to default!
    env.codex.set_global_setting("thread-project-assignments", {"t-manual": {"projectKind": "local", "projectId": "lb"}})
    env.codex.set_global_setting("projectless-thread-ids", ["t-follow"])
    st = env.codex.global_db.stat()
    os.utime(env.codex.global_db, ns=(st.st_atime_ns, st.st_mtime_ns + 2_000_000_000))
    follower._listed_at.clear()
    follower._rests.clear()
    changed, _ = follower.wake(paths=[str(env.codex.global_db)])
    assert changed is True and follower.projects_changed is True
    after_projectless = project_store.project_for_session(by_src["t-follow"])
    assert after_projectless is None or after_projectless.is_default

    # Legacy projectless session manually moved into a non-default project is NEVER yanked back to default.
    env.codex.set_global_setting("projectless-thread-ids", ["t-follow", "t-legacy-manual"])
    env.codex.add_thread("t-legacy-manual", [_turn("u1", "gui design", "ok")],
                         cwd=str(env.tmp / "scratch"), name="GUI Design")
    [created_legacy] = codex_sync.sync(home=env.codex.home, store=env.store, agent_id="main")
    legacy_sid = created_legacy["session_id"]
    env.store.move_session(legacy_sid, proj_manual.id)
    legacy_imp = {
        k: v for k, v in env.store.get_session(legacy_sid)["imported_from"].items()
        if k not in ("external_project", "placed_project_id")
    }
    env.store.update_session(legacy_sid, imported_from={**legacy_imp, "placed": True})
    assert codex_sync.sync(home=env.codex.home, store=env.store, agent_id="main") == []
    assert project_store.project_for_session(legacy_sid).id == proj_manual.id


def test_codex_project_sources_and_encoding_redaction(env) -> None:
    d1 = env.ws / "CatalogProj"
    d2 = env.ws / "ThreadColProj"
    d3 = env.ws / "LocalJsonProj"
    for d in (d1, d2, d3):
        d.mkdir()
    env.codex.add_project("p-cat", "CatalogProj", [str(d1)])
    env.codex.add_project("p-col", "ThreadColProj", [str(d2)])
    # Local project defined ONLY in global state local-projects (not in state_5 projects table).
    env.codex.set_global_setting("local-projects", {
        "local-only": {"id": "local-only", "name": "LocalJsonProj", "rootPaths": [str(d3)]},
    })
    env.codex.set_global_setting("thread-project-assignments", {
        "t-local-only": {"projectKind": "local", "projectId": "local-only"},
    })
    env.codex.add_catalog_row("t-cat", "Cat title", project_id="p-cat")
    env.codex.add_thread("t-cat", [_turn("u1", "a", "b")], cwd=str(env.ws / "Gone1"))
    env.codex.add_thread("t-col", [_turn("u1", "a", "b")], cwd=str(env.ws / "Gone2"), project_id="p-col")
    env.codex.add_thread("t-local-only", [_turn("u1", "a", "b")], cwd=str(env.ws / "Gone3"))

    results = {r["source_id"]: r["session_id"] for r in codex_sync.sync(home=env.codex.home, store=env.store, agent_id="main")}
    assert project_store.project_for_session(results["t-cat"]).name == "CatalogProj"
    assert project_store.project_for_session(results["t-col"]).name == "ThreadColProj"
    assert project_store.project_for_session(results["t-local-only"]).name == "LocalJsonProj"

    # reading.encode/decode preserves external_project and projectless and redacts secrets in project name.
    secret = "sk-proj-" + "A1b2" * 10
    item = bring.Item(
        CODEX, "id1", f"Title {secret}", "/work", 100.0,
        external_project={"id": "p1", "name": f"Proj {secret}", "roots": ["/work"]},
        projectless=False,
    )
    encoded = reading.encode(item, reading.Reading(None, 0, []))
    assert secret not in json.dumps(encoded)
    decoded = reading.decode(encoded)
    assert decoded.external_project == {"id": "p1", "name": "Proj [secret removed]", "roots": ["/work"]}
    assert decoded.projectless is False


# ---------------------------------------------------------------------------
# Problem 2: Codex session title sync & auto-title interaction
# ---------------------------------------------------------------------------


def test_codex_canonical_title_precedence_across_all_sources(env) -> None:
    d = env.ws / "Titles"
    d.mkdir()
    # 1. pending_observed_title in codex.db beats state_5.name.
    env.codex.add_thread("t-pending", [_turn("u1", "raw", "ok")], cwd=str(d), title="raw", name="Old name")
    env.codex.add_catalog_row("t-pending", "Brand new UI rename", pending_observed_title=1)

    # 2. state_5.name beats session_index and codex.db (non-pending) and state_5.title.
    env.codex.add_thread("t-name", [_turn("u1", "raw", "ok")], cwd=str(d), title="raw", name="State5 name")
    env.codex.append_index_title("t-name", "Older index name")
    env.codex.add_catalog_row("t-name", "Catalog name")

    # 3. session_index.jsonl beats codex.db and state_5.title when state_5.name is empty.
    env.codex.add_thread("t-idx", [_turn("u1", "raw", "ok")], cwd=str(d), title="raw", name=None)
    env.codex.append_index_title("t-idx", "CLI rename")
    env.codex.add_catalog_row("t-idx", "raw")

    # 4. codex.db display_title (local host, missing_candidate=0) beats state_5.title when name & index absent.
    env.codex.add_thread("t-cat", [_turn("u1", "raw", "ok")], cwd=str(d), title="raw", name="")
    env.codex.add_catalog_row("t-cat", "Catalog display title")
    env.codex.add_catalog_row("t-cat", "Remote chatgpt title", host_id="chatgpt:acct")

    # 5. missing_candidate=1 in codex.db is ignored; falls back to state_5.title.
    env.codex.add_thread("t-miss", [_turn("u1", "raw", "ok")], cwd=str(d), title="Fallback state5 title", name=None)
    env.codex.add_catalog_row("t-miss", "Stale missing title", missing_candidate=1)

    listed = {t.id: t.title for t in codex_threads.threads(env.codex.home)}
    assert listed == {
        "t-pending": "Brand new UI rename",
        "t-name": "State5 name",
        "t-idx": "CLI rename",
        "t-cat": "Catalog display title",
        "t-miss": "Fallback state5 title",
    }
    assert codex_reader.thread_titles(env.codex.home) == listed


def test_codex_title_only_update_at_rest_syncs_without_rereading_rollout(env, monkeypatch) -> None:
    d = env.ws / "TitleSync"
    d.mkdir()
    env.codex.add_thread("t1", [_turn("u1", "你好", "你好！")], cwd=str(d), title="你好", name=None, updated=1000)

    follower = Follower(
        claude_homes=[], claude_app=env.tmp / "Claude", dsh_home=env.tmp / "dsh",
        codex_home=env.codex.home, antigravity_homes=[], cursor_homes=[], hermes_homes=[],
        store=env.store,
    )
    changed, _ = follower.wake(everything=True)
    assert changed is True
    [row] = env.store.list_sessions(limit=5)
    sid = row["id"]
    assert row["title"] == "你好"

    # Codex Desktop generates name="回应问候" in state_5.sqlite WITHOUT changing rollout or updated_at.
    with sqlite3.connect(env.codex.state_db) as con:
        con.execute("UPDATE threads SET name = ? WHERE id = ?", ("回应问候", "t1"))
    st = env.codex.state_db.stat()
    os.utime(env.codex.state_db, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000_000))

    # Fail if rollout is opened/parsed for a title-only rename!
    monkeypatch.setattr(codex_reader, "parse", lambda *a, **kw: (_ for _ in ()).throw(AssertionError("rollout parsed")))

    follower._listed_at.clear()
    changed, _ = follower.wake(paths=[str(env.codex.state_db)])
    assert changed is True
    assert sid in follower.sessions_changed
    updated = env.store.get_session(sid)
    assert updated["title"] == "回应问候"
    assert updated["imported_from"]["title"] == "回应问候"

    # Next pass with nothing changed performs zero writes.
    conversation = env.store._open(sid)[0]
    stamp_before = conversation.ask(lambda db: db.execute("SELECT max(changed) FROM item").fetchone()[0])
    assert codex_sync.sync(home=env.codex.home, store=env.store, agent_id="main") == []
    stamp_after = conversation.ask(lambda db: db.execute("SELECT max(changed) FROM item").fetchone()[0])
    assert stamp_after == stamp_before


def test_reconciles_auto_titled_clobbers_and_blocks_future_auto_title(env, monkeypatch) -> None:
    d = env.ws / "Reconcile"
    d.mkdir()
    # Case 1: imported_from has title, but OP _maybe_auto_title clobbered it.
    env.codex.add_thread("t-resume", [_turn("u1", "帮我投一下简历", "好的")], cwd=str(d),
                         title="帮我投一下简历", name="寻找国内外求职投递方案")
    # Case 2: legacy imported_from without title key, clobbered by _auto_titled.
    env.codex.add_thread("t-greet", [_turn("u1", "你好", "你好")], cwd=str(d),
                         title="你好", name="回应问候")
    # Case 3: legacy imported_from without title key, state_5.name empty, codex.db has display_title.
    env.codex.add_thread("t-aml", [_turn("u1", "赵老师", "收到")], cwd=str(d),
                         title="赵老师，宇豪的单位是阿里国际，管理主页的同学写错了", name=None)
    env.codex.add_catalog_row("t-aml", "赵老师，宇豪的单位是阿里国际，管理主页的同学写错了")
    # Case 4: user manually renamed (_user_titled=True) -> MUST NOT be overwritten.
    env.codex.add_thread("t-user", [_turn("u1", "hello", "hi")], cwd=str(d),
                         title="hello", name="Codex title")

    results = {r["source_id"]: r["session_id"] for r in codex_sync.sync(home=env.codex.home, store=env.store, agent_id="main")}

    # Simulate the exact clobbered states from the old _maybe_auto_title bug.
    env.store.update_session(
        results["t-resume"], title="投递国内外求职简历", _auto_titled=True, _title_gen_count=1,
    )
    greet_imp = {k: v for k, v in env.store.get_session(results["t-greet"])["imported_from"].items() if k != "title"}
    env.store.update_session(
        results["t-greet"], title="跟你聊天", _auto_titled=True, _title_gen_count=1, imported_from=greet_imp,
    )
    aml_imp = {k: v for k, v in env.store.get_session(results["t-aml"])["imported_from"].items() if k != "title"}
    env.store.update_session(
        results["t-aml"], title="排查 GitHub 发布与更新论文链接", _auto_titled=True, _title_gen_count=1,
        imported_from=aml_imp,
    )
    env.store.update_session(results["t-user"], title="My manual title", _user_titled=True)

    reconciled = {r["source_id"]: r for r in codex_sync.sync(home=env.codex.home, store=env.store, agent_id="main")}
    assert set(reconciled) == {"t-resume", "t-greet", "t-aml"}
    assert all(r.get("refreshed") is True for r in reconciled.values())

    assert env.store.get_session(results["t-resume"])["title"] == "寻找国内外求职投递方案"
    assert env.store.get_session(results["t-resume"])["extra_meta"]["_auto_titled"] is False
    assert env.store.get_session(results["t-greet"])["title"] == "回应问候"
    assert env.store.get_session(results["t-aml"])["title"] == "赵老师，宇豪的单位是阿里国际，管理主页的同学写错了"
    assert env.store.get_session(results["t-user"])["title"] == "My manual title"

    # Now verify _maybe_auto_title refuses to clobber the synced session on subsequent turns in OpenProgram.
    class Inline:
        def __init__(self, target, daemon=None):
            self.target = target

        def start(self):
            self.target()

    llm_calls: list[str] = []
    monkeypatch.setattr(titles, "threading", SimpleNamespace(Thread=Inline))
    monkeypatch.setattr(titles, "_generate_title_from_context", lambda ctx: llm_calls.append(ctx) or "Overwritten title")

    sid = results["t-resume"]
    row = env.store.get_session(sid)
    titles._maybe_auto_title(env.store, sid, row, "继续帮我投递新加坡岗位", "好的，已整理。")
    assert llm_calls == []
    assert env.store.get_session(sid)["title"] == "寻找国内外求职投递方案"

    # Explicit "Generate a name" in the session menu locks the title on an external session so sync keeps it.
    class FakeSocket:
        frames: list = []

        async def send_text(self, text: str) -> None:
            self.frames.append(json.loads(text))

    monkeypatch.setattr(server, "_sessions", {})
    monkeypatch.setattr(server, "_broadcast", lambda _text: None)

    async def run_generate() -> None:
        task = await ws_session.handle_rename_session(FakeSocket(), {"session_id": sid})
        if task is not None:
            await task

    asyncio.run(run_generate())
    after_gen = env.store.get_session(sid)
    assert after_gen["title"] == "Overwritten title"
    assert after_gen["extra_meta"]["_user_titled"] is True

    # Codex renaming later does NOT overwrite the title the user explicitly generated here.
    with sqlite3.connect(env.codex.state_db) as con:
        con.execute("UPDATE threads SET name = ? WHERE id = ?", ("Codex renamed again", "t-resume"))
    assert codex_sync.sync(home=env.codex.home, store=env.store, agent_id="main") == []
    assert env.store.get_session(sid)["title"] == "Overwritten title"


def test_app_files_classifies_codex_project_and_title_metadata_stores(tmp_path: Path) -> None:
    codex_dir = tmp_path / "codex"
    codex_dir.mkdir()
    files = AppFiles(
        claude_homes=[], claude_apps=[], dsh_home=tmp_path / "dsh", codex_home=codex_dir,
        antigravity_homes=[], cursor_homes=[], hermes_homes=[],
    )

    def kind(rel: str):
        found = files.of(str(codex_dir / rel))
        return found and found[:2]

    for rel in (
        "state_5.sqlite",
        "state_5.sqlite-wal",
        ".codex-global-state.sqlite",
        ".codex-global-state.sqlite-wal",
        ".codex-global-state.json",
        "session_index.jsonl",
        "sqlite/codex.db",
        "sqlite/codex.db-wal",
    ):
        assert kind(rel) == (CODEX, Kind.LIST), rel

    for ignored in (
        "state_5.sqlite-shm",
        ".codex-global-state.sqlite-shm",
        "sqlite/codex.db-shm",
        "logs_2.sqlite",
    ):
        assert kind(ignored) is None, ignored


def test_codex_files_preamble_titles_are_cleaned_across_threads_and_canonical_titles(env) -> None:
    d = env.ws / "CodexPreamble"
    d.mkdir()
    multiline_preamble = (
        "# Files mentioned by the user:\n"
        "- [main.py](/Users/me/proj/main.py)\n\n"
        "## My request:\n"
        "Fix the websocket reconnect loop"
    )
    flattened_preamble = "# Files pasted by the user: - a.py ## My request: Refactor SQLite indexing"
    truncated_preamble = "# Files mentioned by the user:\n- [notes.md](/Users/me/notes.md)"

    # 1. Multiline preamble in state_5.title.
    env.codex.add_thread(
        "t-multi", [_turn("u1", "Fix the websocket reconnect loop", "Done.")],
        cwd=str(d), title=multiline_preamble, name=None,
    )
    # 2. Flattened single-line preamble in codex.db display_title.
    env.codex.add_thread(
        "t-flat", [_turn("u1", "Refactor SQLite indexing", "Done.")],
        cwd=str(d), title=truncated_preamble, name=None,
    )
    env.codex.add_catalog_row("t-flat", flattened_preamble)
    # 3. Truncated preamble in state_5.name falls through to clean session_index.jsonl title.
    env.codex.add_thread(
        "t-trunc-idx", [_turn("u1", "Explain caching", "Done.")],
        cwd=str(d), title=truncated_preamble, name=truncated_preamble,
    )
    env.codex.append_index_title("t-trunc-idx", "Explain caching cleanly")
    # 4. All metadata titles are truncated preambles -> canonical_titles omits raw scaffolding,
    #    and codex_sync falls back to the rollout's first user message.
    env.codex.add_thread(
        "t-all-trunc", [_turn("u1", "Real rollout question", "Answer.")],
        cwd=str(d), title=truncated_preamble, name=truncated_preamble,
    )
    env.codex.add_catalog_row("t-all-trunc", truncated_preamble)

    listed = {t.id: t.title for t in codex_threads.threads(env.codex.home)}
    assert listed == {
        "t-multi": "Fix the websocket reconnect loop",
        "t-flat": "Refactor SQLite indexing",
        "t-trunc-idx": "Explain caching cleanly",
        "t-all-trunc": "",
    }
    canon = codex_threads.canonical_titles(env.codex.home)
    assert canon == {
        "t-multi": "Fix the websocket reconnect loop",
        "t-flat": "Refactor SQLite indexing",
        "t-trunc-idx": "Explain caching cleanly",
    }

    synced = {
        r["source_id"]: env.store.get_session(r["session_id"])["title"]
        for r in codex_sync.sync(home=env.codex.home, store=env.store, agent_id="main")
    }
    assert synced == {
        "t-multi": "Fix the websocket reconnect loop",
        "t-flat": "Refactor SQLite indexing",
        "t-trunc-idx": "Explain caching cleanly",
        "t-all-trunc": "Real rollout question",
    }

    # Already-imported Codex session at rest with truncated `# Files mentioned by the user:` metadata
    # (item.title == "") and an attachment-only first user message repairs from the next user message!
    env.codex.add_thread(
        "t-attach-skip",
        [
            _turn("u1", '[attachment: paper.pdf (pdf, 42 KB) @json "/tmp/paper.pdf"]', "Got the PDF.", minute=1),
            _turn("u2", "Summarize section 3 findings", "Here is the summary.", minute=2),
        ],
        cwd=str(d), title=truncated_preamble, name=truncated_preamble,
    )
    [created] = codex_sync.sync(home=env.codex.home, store=env.store, agent_id="main")
    attach_sid = created["session_id"]
    # Simulate an older pre-fix imported session stuck on the raw preamble title.
    env.store.update_session(
        attach_sid,
        title=truncated_preamble,
        imported_from={**env.store.get_session(attach_sid)["imported_from"], "title": truncated_preamble},
    )

    repaired = codex_sync.sync(home=env.codex.home, store=env.store, agent_id="main")
    assert len(repaired) == 1
    assert repaired[0]["session_id"] == attach_sid
    assert repaired[0].get("refreshed") is True
    assert repaired[0].get("title") == "Summarize section 3 findings"
    assert env.store.get_session(attach_sid)["title"] == "Summarize section 3 findings"

    # Subsequent at-rest sync is a no-op with zero writes.
    conv_rec = env.store._open(attach_sid)[0]
    stamp_before = conv_rec.ask(lambda db: db.execute("SELECT max(changed) FROM item").fetchone()[0])
    assert codex_sync.sync(home=env.codex.home, store=env.store, agent_id="main") == []
    stamp_after = conv_rec.ask(lambda db: db.execute("SELECT max(changed) FROM item").fetchone()[0])
    assert stamp_after == stamp_before
